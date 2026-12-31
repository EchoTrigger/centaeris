"""Test rule evaluation at the login and personnel transaction boundaries."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from threading import Barrier, Event
from time import monotonic
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from django.db import OperationalError, connection, transaction
from django.db.models import F
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from . import identity, identity_group_plan as plans
from .identity_cel_contract import CelBatch, CelUnavailable
from .identity_contract import SsoRejected
from .identity_group_fixtures import published_rule
from .identity_sync import PersonnelBatch, reconcile_people
from .models import (
    BrowserLoginSession, ExternalIdentity, IdentityAuditEvent, IdentityGroup, IdentityGroupMatch, IdentityGroupRevocation,
    IdentityGroupRule, IdentityGroupRuleDefinition, IdentityGroupVerification, IdentityProviderRegistration,
    IdentitySubjectState,
    IdentitySyncReceipt, WorkspaceGroup,
)
from .test_identity_provisioning import ProvisioningFlow
from .test_managed_identity_providers import LOGIN, ORIGIN


class ColdPoolTests(TestCase):
    def test_concurrent_cold_requests_share_one_bounded_attempt_and_recover(self):
        plans.close_evaluator()
        self.addCleanup(plans.close_evaluator)
        started, release = Event(), Event()
        query = CelBatch(('size(attributes["user"]) <= 8',), (), frozenset({"user"}), "v1")

        def blocked_start(*, startup_timeout):
            started.set()
            release.wait(timeout=5)
            raise CelUnavailable("private-marker")

        with patch.object(plans, "CelPool", side_effect=blocked_start) as create, ThreadPoolExecutor(6) as callers:
            try:
                # One startup owner and four queued callers. Overflow fails immediately.
                deadline = monotonic() + 2
                requests = [callers.submit(plans.evaluate_batch, query, deadline=deadline) for _ in range(6)]
                self.assertTrue(started.wait(timeout=1))
                done, pending = wait(requests, timeout=1, return_when=FIRST_COMPLETED)
                self.assertEqual((len(done), len(pending)), (1, 5))
                for request in requests:
                    with self.assertRaisesRegex(CelUnavailable, "^identity_group_evaluator_unavailable$"):
                        request.result(timeout=3)
                self.assertEqual(create.call_count, 1)
                self.assertLessEqual(create.call_args.kwargs["startup_timeout"], 2)
            finally:
                release.set()
                plans.close_evaluator()
        self.assertEqual(plans.evaluate_batch(query), (False,))


@override_settings(WEB_ORIGIN=ORIGIN)
class GroupPlanTests(ProvisioningFlow, TransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        super().setUp()
        self.enable(allowedAttributes=["number", "unrelated"])
        self.server.claims = {"number": "00000001", "unrelated": "private-marker"}
        self.rule = published_rule(
            target=self.target("First"), provider_id="campus", conditions={"match": "all", "conditions": [
                {"attribute": "number", "operator": "lengthAtMost", "values": [8]},
            ]},
        )

    def target(self, name):
        group = WorkspaceGroup.objects.create(workspace=self.workspace, createdBy=self.user, name=name)
        return IdentityGroup.objects.create(group=group)

    def batch(self, *people):
        return PersonnelBatch.model_validate({
            "requestId": uuid4(), "providerId": "campus", "observedAt": timezone.now(),
            "kind": "delta", "people": list(people),
        })

    def test_login_and_sync_evaluate_only_referenced_facts_and_once_per_definition_outside_locks(self):
        other = IdentityGroupRule.objects.create(
            definition=self.rule.definition, target=self.target("Second"), provider_id="campus",
            conditions=self.rule.conditions, version=1, mode="basic",
        )
        evaluate = plans.evaluate_batch
        observed = []

        def observe(batch, **kwargs):
            observed.append((connection.in_atomic_block, len(batch.rules), batch.attributes))
            return evaluate(batch, **kwargs)

        with patch.object(plans, "evaluate_batch", side_effect=observe):
            self.sign_in()
            self.assertCountEqual(IdentityGroupMatch.objects.values_list("rule_id", flat=True),
                                  [self.rule.pk, other.pk])
            batch = self.batch({"subject": "test-alice", "enabled": True, "attributes": {"number": "000000001"}})
            result = reconcile_people(batch, apply=True)
            self.assertEqual(reconcile_people(batch, apply=True), result)
        self.assertEqual(observed, [(False, 1, (("number", "00000001"),)), (False, 1, (("number", "000000001"),))])
        self.assertFalse(IdentityGroupMatch.objects.exists())

    def test_advanced_login_only_sends_fields_referenced_in_checked_cel(self):
        self.rule.delete()
        IdentityGroupRule.objects.create(
            target=self.rule.target, definition=self.rule.definition, provider_id="campus", version=1,
            mode="advanced", conditions={"expression": 'size(attributes["number"]) <= 8', "policyVersion": 1},
        )
        with patch.object(plans, "evaluate_batch", wraps=plans.evaluate_batch) as evaluate:
            self.sign_in()
            self.assertEqual(evaluate.call_args.args[0].attributes, (("number", "00000001"),))
            self.assertEqual(IdentityGroupMatch.objects.count(), 1)
            batch = self.batch({"subject": "test-alice", "enabled": True,
                                "attributes": {"number": False, "unrelated": False}})
            reconcile_people(batch, apply=True)
            self.assertEqual(evaluate.call_args.args[0].invalid, {"number"})
            self.assertFalse(IdentityGroupMatch.objects.exists())

    def test_worker_is_reused_until_shutdown_and_warmup_failure_cannot_block_revocation(self):
        plans.close_evaluator()
        self.addCleanup(plans.close_evaluator)
        with patch.object(plans, "CelPool", side_effect=CelUnavailable("private-marker")):
            with self.assertLogs(plans.__name__, level="WARNING") as logged:
                plans.warm_evaluator()
            self.assertNotIn("private-marker", str(logged.output))
        with patch.object(plans, "CelPool", wraps=plans.CelPool) as create:
            plans.warm_evaluator()
            self.assertEqual(create.call_count, 1)
            self.sign_in()
            self.sign_in()
            self.assertEqual(create.call_count, 1)
            plans.close_evaluator()
            self.sign_in()
            self.assertEqual(create.call_count, 2)

    def test_deactivation_during_evaluation_cannot_apply_the_first_login_plan(self):
        evaluate = plans.evaluate_batch

        def deactivate(batch, **kwargs):
            result = evaluate(batch, **kwargs)
            IdentityGroupRuleDefinition.objects.update(state="inactive")
            return result

        with patch.object(plans, "evaluate_batch", side_effect=deactivate) as calls:
            self.sign_in()
        self.assertEqual(calls.call_count, 1)
        self.assertFalse(IdentityGroupMatch.objects.exists())
        self.assertEqual(ExternalIdentity.objects.count(), 1)
        self.assertEqual(IdentityAuditEvent.objects.filter(action="account_provisioned").count(), 1)

    def test_bound_logins_share_provider_reads_but_exclude_writers(self):
        for account in ("alice", "bob"):
            self.sign_in(account=account)
        pending = [self.begin(account) for account in ("alice", "bob")]
        ready, release = Barrier(3, timeout=10), Event()
        check = identity.check_logout_window

        def pause(principal, attempt):
            check(principal, attempt)
            ready.wait()
            if not release.wait(timeout=10):
                raise TimeoutError()

        def finish(browser, callback):
            try:
                return browser.get(callback)["Location"]
            finally:
                connection.close()

        with patch.object(identity, "check_logout_window", side_effect=pause), ThreadPoolExecutor(2) as pool:
            callbacks = [pool.submit(finish, *item) for item in pending]
            try:
                ready.wait()
                with self.assertRaises(OperationalError) as locked, transaction.atomic():
                    IdentityProviderRegistration.objects.select_for_update(nowait=True).get(pk="campus")
                self.assertEqual(locked.exception.__cause__.sqlstate, "55P03")
            finally:
                release.set()
            for callback in callbacks:
                self.assertEqual(callback.result(timeout=10), ORIGIN + "/workspaces")
        self.assertEqual(IdentityGroupMatch.objects.count(), 2)

    def test_account_revocation_committed_before_the_user_lock_cancels_a_resume(self):
        other = self.sign_in()
        guest = self.sign_in()
        BrowserLoginSession.objects.filter(pk=guest.session.session_key).update(expire_date=timezone.now())
        callback = self.approve(self.post(LOGIN, {"resume": True, "returnTo": "/workspaces"}, guest))
        directory = identity.directory_sign_in
        statuses = []

        def revoke():
            try:
                return self.post("/api/account/login-sessions/revoke-all", {"confirm": True}, other).status_code
            finally:
                connection.close()

        def before_user_lock(*args):
            result = directory(*args)
            statuses.append(pool.submit(revoke).result(timeout=10))
            return result

        with ThreadPoolExecutor(1) as pool, patch.object(identity, "directory_sign_in", side_effect=before_user_lock):
            response = guest.get(callback)
        self.assertEqual(statuses, [200])
        self.assertIn("sso_state_invalid", response["Location"])
        self.assertEqual(guest.get("/api/me").status_code, 401)

    def test_resume_retries_once_after_concurrent_publication_for_the_same_subject(self):
        guest = self.sign_in()
        session = BrowserLoginSession.objects.get(pk=guest.session.session_key)
        BrowserLoginSession.objects.filter(pk=session.pk).update(expire_date=timezone.now())
        callback = self.approve(self.post(LOGIN, {"resume": True, "returnTo": "/workspaces"}, guest))
        evaluate = plans.evaluate_batch

        def change_once(batch, **kwargs):
            result = evaluate(batch, **kwargs)
            IdentityGroupRuleDefinition.objects.filter(version=1).update(version=2)
            return result

        with patch.object(plans, "evaluate_batch", side_effect=change_once) as calls:
            response = guest.get(callback)
        self.assertEqual(response["Location"], ORIGIN + "/workspaces")
        self.assertEqual(calls.call_count, 2)
        self.assertEqual(guest.get("/api/me").json()["user"]["id"], str(session.user_id))
        self.assertNotIn("resumeIdentityId", guest.session)

    def test_repeated_publication_changes_abort_the_sign_in_after_one_retry(self):
        evaluate = plans.evaluate_batch

        def change(batch, **kwargs):
            result = evaluate(batch, **kwargs)
            IdentityGroupRuleDefinition.objects.update(version=F("version") + 1)
            return result

        with patch.object(plans, "evaluate_batch", side_effect=change) as calls:
            self.sign_in("/login?ssoError=identity_groups_changed")
        self.assertEqual(calls.call_count, 2)
        self.no_account()
        self.assertFalse(IdentityGroupVerification.objects.exists())

    def test_mixed_batch_failure_is_atomic_and_explicit_stop_is_independent(self):
        browser = self.sign_in()
        self.sign_in(account="bob")
        stop = {"subject": "test-alice", "enabled": False}
        restore = {"subject": "test-alice", "enabled": True, "attributes": {"number": "00000001"}}
        mixed = self.batch(stop, {"subject": "test-bob", "enabled": True, "attributes": {}})
        with patch.object(plans, "evaluate_batch", side_effect=CelUnavailable("private-marker")):
            self.sign_in("/login?ssoError=identity_group_evaluator_unavailable")
            with self.assertRaises(SsoRejected) as failure:
                reconcile_people(mixed, apply=True)
            self.assertEqual((failure.exception.code, failure.exception.status),
                             ("identity_group_evaluator_unavailable", 503))
            self.assertEqual(browser.get("/api/me").status_code, 200)
            self.assertEqual(ExternalIdentity.objects.count(), 2)
            self.assertFalse(IdentitySyncReceipt.objects.exists())
            self.assertFalse(IdentitySubjectState.objects.exists())
            self.assertNotIn("private-marker", str(list(IdentityAuditEvent.objects.values())))
            reconcile_people(self.batch(stop), apply=True)
            self.assertEqual(browser.get("/api/me").status_code, 401)
        self.assertEqual(IdentityGroupRevocation.objects.count(), 1)
        self.assertEqual(IdentityGroupMatch.objects.count(), 1)
        reconcile_people(self.batch(restore), apply=True)
        self.assertEqual(IdentityGroupMatch.objects.count(), 2)

    def assert_sync_drift_rejected(self, change):
        self.sign_in()
        values = {"enabled": True, "attributes": {"number": "00000001"}}
        batch = self.batch({"subject": "test-alice", **values}, {"subject": "test-new", **values})
        evaluate = plans.evaluate_batch

        def drift(data, **kwargs):
            result = evaluate(data, **kwargs)
            change(ExternalIdentity.objects.get())
            return result

        with patch.object(plans, "evaluate_batch", side_effect=drift) as calls, self.assertRaises(SsoRejected) as error:
            reconcile_people(batch, apply=True)
        self.assertEqual((error.exception.code, error.exception.status), ("identity_sync_preview_changed", 409))
        self.assertEqual(calls.call_count, 1)
        self.assertFalse(IdentitySyncReceipt.objects.exists())
        self.assertFalse(IdentitySubjectState.objects.exists())
        self.assertFalse(IdentityGroupVerification.objects.filter(membership=self.membership).exists())

    def test_sync_cannot_retarget_a_subject_rebound_during_evaluation(self):
        def rebind(identity):
            identity.delete()
            ExternalIdentity.objects.create(user=self.user, provider_id="campus", subject="test-alice",
                                            provider_fingerprint=identity.provider_fingerprint)
        self.assert_sync_drift_rejected(rebind)

    def test_sync_cannot_attach_old_attributes_to_a_newly_linked_subject(self):
        def bind(identity):
            ExternalIdentity.objects.create(user=self.user, provider_id="campus", subject="test-new",
                                            provider_fingerprint=identity.provider_fingerprint)
        self.assert_sync_drift_rejected(bind)

    def test_sync_cannot_retry_with_a_new_access_revision(self):
        self.assert_sync_drift_rejected(lambda identity: IdentityProviderRegistration.objects.filter(
            pk=identity.provider_id,
        ).update(access_revision=F("access_revision") + 1))

    def test_newer_disable_during_sync_supersedes_old_attribute_results(self):
        self.sign_in()
        batch = self.batch({"subject": "test-alice", "enabled": True, "attributes": {"number": "00000001"}})
        evaluate = plans.evaluate_batch

        def stop(batch, **kwargs):
            result = evaluate(batch, **kwargs)
            reconcile_people(self.batch({"subject": "test-alice", "enabled": False}), apply=True)
            return result

        with patch.object(plans, "evaluate_batch", side_effect=stop) as calls:
            result = reconcile_people(batch, apply=True)
        self.assertEqual(calls.call_count, 1)
        self.assertEqual(result["counts"]["ignored"], 1)
        self.assertFalse(IdentitySubjectState.objects.get().enabled)
        self.assertFalse(IdentityGroupMatch.objects.exists())
