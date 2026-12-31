import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.db.models import F
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from .models import AgentRun, ModelConfig, ModelProvider, Session, SessionTitleJob, Workspace, WorkspaceMembership, WorkspaceModelAccess, WorkspaceModelDefaults
from .session_titles import TITLE_INSTRUCTIONS, TitleAccessLost, enqueue_session_title, process_session_title
from .model_background import title_request
from .testing import create_session


class TitleDeadlineTests(SimpleTestCase):
    def setUp(self):
        self.job = SimpleNamespace(session_id="session-title", firstRun=SimpleNamespace(prompt="請分析這份資料"),
                                   thinkingMode="low")
        self.model = SimpleNamespace(maxOutputTokens=4096)
        self.route = self.enterContext(patch("app_core.model_background._route", return_value={"api": "openai-responses"}))
        self.enterContext(patch("app_core.model_background.release_model_connection"))

    def test_tools_absent_and_original_script_returned(self):
        authorize = Mock()

        def dispatch(operation, timeout, prepare):
            self.assertEqual((operation, timeout), ("title", 1))
            payload = prepare()
            self.assertEqual(payload, {"api": "openai-responses", "prompt": self.job.firstRun.prompt,
                                       "instructions": TITLE_INSTRUCTIONS, "thinkingMode": "low", "maxOutputTokens": 256})
            return {"title": "資料分析"}

        with patch("app_core.model_background._call", side_effect=dispatch):
            self.assertEqual(title_request(self.job, self.model, TITLE_INSTRUCTIONS, 1, authorize), "資料分析")
        self.route.assert_called_once_with(self.model, self.job.session_id)
        authorize.assert_called_once()

    def test_revocation_after_client_setup_never_sends_the_first_prompt(self):
        child = Mock()
        with patch("app_core.model_background._client", return_value=(child, False)):
            with self.assertRaises(TitleAccessLost):
                title_request(self.job, self.model, TITLE_INSTRUCTIONS, 1, Mock(side_effect=TitleAccessLost))
        self.route.assert_called_once()
        child.stdin.write.assert_not_called()
        child.kill.assert_called_once()

    def test_request_deadline_cancels_slow_client(self):
        child = Mock()
        with (patch("app_core.model_background._client", return_value=(child, False)),
              patch("app_core.model_background.monotonic", side_effect=[0, 0, 2])):
            with self.assertRaises(TimeoutError):
                title_request(self.job, self.model, TITLE_INSTRUCTIONS, 1, Mock())
        child.stdin.write.assert_not_called()
        child.kill.assert_called_once()


@override_settings(SESSION_TITLE_TIMEOUT_SECONDS=3)
class SessionTitleTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="title-owner")
        self.workspace = Workspace.objects.create(name="Titles", createdBy=self.user)
        self.member = WorkspaceMembership.objects.create(workspace=self.workspace, user=self.user, role="owner")
        self.provider = ModelProvider.objects.create(workspace=self.workspace, displayName="Title model",
            api="openai-responses", apiBase="https://example.invalid/v1")
        from .credentials import encrypt_credential_secret
        from .models import ProviderCredential
        self.credential = ProviderCredential.objects.create(provider=self.provider, displayName="Titles",
            encryptedSecret=encrypt_credential_secret("fixture"), createdBy=self.user, updatedBy=self.user)
        self.model = ModelConfig.objects.create(provider=self.provider, modelName="title-model",
            thinkingModes=["low", "high"], thinkingMode="high")
        WorkspaceModelDefaults.objects.create(workspace=self.workspace, titleModelConfig=self.model)
        self.session = create_session(workspace=self.workspace, owner=self.user, title="初始标题")
        self.run = AgentRun.objects.create(workspace=self.workspace, session=self.session,
            user=self.user, modelConfig=self.model, prompt="請分析繁體中文資料")

    def job(self):
        return enqueue_session_title(self.session, self.run)

    def test_worker_title_rechecks_authority_and_credential_before_publication(self):
        from .models import ModelRunLog

        credential = self.credential
        job = self.job()

        def rotate(operation, timeout, prepare):
            self.assertEqual(operation, "title")
            body = prepare()
            self.assertEqual(body["prompt"], self.run.prompt)
            self.assertEqual(body["api"], "openai-responses")
            credential.version += 1
            credential.save()
            return {"title": "Ignored"}

        with patch("app_core.model_background._call", side_effect=rotate) as call:
            process_session_title(job.pk)
            process_session_title(job.pk)
            call.assert_called_once()
        job.refresh_from_db()
        self.session.refresh_from_db()
        self.assertEqual(job.status, "skipped")
        self.assertEqual(self.session.title, "初始标题")
        self.assertFalse(ModelRunLog.objects.exists())

    def test_same_source_enqueued_once_after_commit(self):
        with patch("app_core.session_titles._publish") as publish, self.captureOnCommitCallbacks(execute=True):
            job = self.job()
            self.assertEqual(self.job().pk, job.pk)
        publish.assert_called_once_with(job.pk)
        second = AgentRun.objects.create(workspace=self.workspace, session=self.session,
            user=self.user, modelConfig=self.model, prompt="later prompt")
        self.assertIsNone(enqueue_session_title(self.session, second))

    def test_cjk_output_and_session_order_are_preserved(self):
        job = self.job()
        before = self.session.updatedAt
        with self.assertLogs("app_core.session_titles", level="INFO") as logs, patch(
            "app_core.model_background.title_request", new=Mock(return_value="繁體中文資料分析")
        ) as generate:
            process_session_title(job.pk)
        self.session.refresh_from_db()
        self.assertEqual(self.session.title, "繁體中文資料分析")
        self.assertEqual(self.session.updatedAt, before)
        self.assertEqual((generate.call_args.args[0].firstRun.prompt, generate.call_args.args[0].thinkingMode), (self.run.prompt, "low"))
        self.assertEqual(generate.call_args.args[0].session_id, self.session.pk)
        record = json.loads(logs.records[0].getMessage())
        self.assertEqual((record["event"], record["jobId"], record["status"], record["reason"]),
                         ("sessionTitleOutcome", job.pk, "complete", "published"))
        self.assertGreaterEqual(record["elapsedMs"], 0)
        self.assertGreaterEqual(record["queueMs"], 0)
        self.assertNotIn(self.run.prompt, logs.records[0].getMessage())
        self.assertNotIn("繁體中文資料分析", logs.records[0].getMessage())
        with patch("app_core.model_background.title_request") as repeated:
            process_session_title(job.pk)
        repeated.assert_not_called()

    def test_manual_rename_wins_even_when_identical_to_initial_title(self):
        job = self.job()

        def rename(*args):
            Session.objects.filter(pk=self.session.pk).update(
                title="初始标题", titleRevision=F("titleRevision") + 1)

            return "模型标题"

        with patch("app_core.model_background.title_request", new=rename):
            process_session_title(job.pk)
        self.session.refresh_from_db()
        self.assertEqual(self.session.title, "初始标题")
        job.refresh_from_db()
        self.assertEqual(job.status, "skipped")

    def test_timeout_keeps_initial_title(self):
        job = self.job()
        with self.assertLogs("app_core.session_titles", level="WARNING") as logs, patch(
            "app_core.model_background.title_request", new=Mock(side_effect=TimeoutError("private provider detail"))
        ):
            process_session_title(job.pk)
        self.session.refresh_from_db()
        job.refresh_from_db()
        self.assertEqual(self.session.title, "初始标题")
        self.assertEqual(job.status, "failed")
        record = json.loads(logs.records[0].getMessage())
        self.assertEqual((record["status"], record["reason"], record["errorClass"]),
                         ("failed", "timeout", "TimeoutError"))
        self.assertNotIn("private provider detail", logs.records[0].getMessage())

    def test_failure_diagnostics_redact_provider_messages(self):
        from .model_adapter.common import ModelProviderError
        job = self.job()
        errors = [(RuntimeError("secret prompt and credential"), "generation_failed"),
                  (ValueError("title_incomplete"), "title_incomplete"),
                  (ModelProviderError("provider_authentication_failed", 401), "provider_authentication_failed")]
        for error, reason in errors:
            with self.subTest(reason=reason):
                SessionTitleJob.objects.filter(pk=job.pk).update(status="pending")
                with self.assertLogs("app_core.session_titles", level="WARNING") as logs, patch(
                    "app_core.model_background.title_request", new=Mock(side_effect=error)
                ):
                    process_session_title(job.pk)
                record = json.loads(logs.records[0].getMessage())
                self.assertEqual((record["status"], record["reason"]), ("failed", reason))
                self.assertEqual(record["errorClass"], type(error).__name__)
                if isinstance(error, ModelProviderError):
                    self.assertEqual(record["httpStatus"], 401)
                self.assertNotIn("secret prompt and credential", logs.records[0].getMessage())
                self.assertIsNone(logs.records[0].exc_info)

    def test_queue_publish_failure_is_recorded_without_failing_chat(self):
        with self.assertLogs("app_core.session_titles", level="WARNING") as logs, patch(
            "api.title_queue.app.send_task", side_effect=RuntimeError("private broker endpoint")
        ), self.captureOnCommitCallbacks(execute=True):
            job = self.job()
        job.refresh_from_db()
        self.assertEqual(job.status, "failed")
        record = json.loads(logs.records[0].getMessage())
        self.assertEqual((record["reason"], record["errorClass"]), ("queue_publish_failed", "RuntimeError"))
        self.assertNotIn("private broker endpoint", logs.records[0].getMessage())

    def test_manual_title_before_first_run_is_preserved(self):
        Session.objects.filter(pk=self.session.pk).update(titleRevision=1, title="手動命名")
        self.session.refresh_from_db()
        with self.captureOnCommitCallbacks(execute=True), patch("app_core.session_titles._publish") as publish:
            job = self.job()
        self.assertIsNone(job)
        publish.assert_not_called()

    def test_empty_default_creates_no_job_and_clearing_stops_queued_generation(self):
        WorkspaceModelDefaults.objects.filter(workspace=self.workspace).update(titleModelConfig=None)
        with self.captureOnCommitCallbacks(execute=True), patch("app_core.session_titles._publish") as publish:
            self.assertIsNone(self.job())
        self.assertFalse(SessionTitleJob.objects.exists())
        publish.assert_not_called()
        WorkspaceModelDefaults.objects.filter(workspace=self.workspace).update(titleModelConfig=self.model)
        job = self.job()
        WorkspaceModelDefaults.objects.filter(workspace=self.workspace).update(titleModelConfig=None)
        with patch("app_core.model_background.title_request") as generate:
            process_session_title(job.pk)
        generate.assert_not_called()

    def test_expired_queue_job_never_dispatches(self):
        job = self.job()
        SessionTitleJob.objects.filter(pk=job.pk).update(createdAt=timezone.now() - timedelta(seconds=4))
        with patch("app_core.model_background.title_request") as generate:
            process_session_title(job.pk)
        generate.assert_not_called()

    def test_revoked_membership_unavailable_model_and_cancelled_run_do_not_dispatch(self):
        job = self.job()
        for change in ("membership", "model", "cancelled", "deleted"):
            with self.subTest(change=change):
                SessionTitleJob.objects.filter(pk=job.pk).update(status="pending")
                with patch("app_core.model_background.title_request") as generate:
                    if change == "membership":
                        self.member.delete()
                    elif change == "model":
                        ModelConfig.objects.filter(pk=self.model.pk).update(enabled=False)
                    elif change == "cancelled":
                        AgentRun.objects.filter(pk=self.run.pk).update(status="cancelled")
                    else:
                        Session.objects.filter(pk=self.session.pk).update(status="deleted", deletedAt=timezone.now())
                    process_session_title(job.pk)
                generate.assert_not_called()
                if change == "membership":
                    self.member = WorkspaceMembership.objects.create(workspace=self.workspace, user=self.user, role="owner")
                    AgentRun.objects.filter(pk=self.run.pk).update(membership_ref=self.member.pk)
                ModelConfig.objects.filter(pk=self.model.pk).update(enabled=True)
                AgentRun.objects.filter(pk=self.run.pk).update(status="queued")

    def test_title_and_chat_authorization_are_separate_and_rechecked_after_queueing(self):
        policy = WorkspaceModelAccess.objects.filter(workspace=self.workspace, family_id=self.model.familyId)
        policy.update(title_all_members=False)
        self.assertIsNone(self.job())
        self.assertFalse(SessionTitleJob.objects.exists())
        policy.update(title_all_members=True)
        job = self.job()
        for changes in ({"title_all_members": False}, {"chat_all_members": False}):
            policy.update(**({"title_all_members": True, "chat_all_members": True} | changes))
            SessionTitleJob.objects.filter(pk=job.pk).update(status="pending")
            with patch("app_core.model_background.title_request") as send:
                process_session_title(job.pk)
                send.assert_not_called()
            job.refresh_from_db()
            self.assertEqual(job.status, "skipped")

    def test_queued_title_cannot_follow_its_family_to_a_new_destination(self):
        self._check_title_destination_change(apiBase="https://another.invalid/v1")

    def test_queued_title_cannot_change_protocol_at_the_same_address(self):
        self._check_title_destination_change(api="openai-completions")

    def _check_title_destination_change(self, **changes):
        job = self.job()
        ModelConfig.objects.filter(pk=self.model.pk).update(isCurrent=False, enabled=False)
        ModelProvider.objects.filter(pk=self.provider.pk).update(**changes)
        self.provider.refresh_from_db()
        replacement = ModelConfig.objects.create(
            provider=self.provider, modelName=self.model.modelName, familyId=self.model.familyId,
            revision=2, thinkingMode="low", thinkingModes=["low"],
        )
        with patch("app_core.model_background.title_request") as send:
            process_session_title(job.pk)
            send.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.status, "skipped")
        session = create_session(workspace=self.workspace, owner=self.user)
        run = AgentRun.objects.create(workspace=self.workspace, session=session, user=self.user,
                                      modelConfig=replacement, prompt="new")
        self.assertEqual(enqueue_session_title(session, run).modelConfig_id, replacement.pk)

    def test_family_revision_used_for_historical_job(self):
        job = self.job()
        ModelConfig.objects.filter(pk=self.model.pk).update(isCurrent=False)
        revision = ModelConfig.objects.create(provider=self.provider, modelName=self.model.modelName,
            familyId=self.model.familyId, revision=2, thinkingMode="low", thinkingModes=["low"])
        with patch("app_core.model_background.title_request", new=Mock(return_value="資料分析")) as generate:
            process_session_title(job.pk)
        self.assertEqual(generate.call_args.args[1].pk, revision.pk)
