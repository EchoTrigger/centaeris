from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from . import model_background
from .model_adapter import common


class ProviderSessionHeaderTests(SimpleTestCase):
    def model(self, template="opencode_zen_go"):
        return SimpleNamespace(id="model", provider=SimpleNamespace(template_id=template))

    def test_goat_routes_runs_retries_titles_and_probes_on_each_protocol(self):
        model = self.model("command_code_goat")
        model.modelName = "fixture"
        sessions = {"a": "session-1", "b": "session-1", "c": "session-2"}

        def get_run(*, id, modelConfig_id):
            self.assertEqual(modelConfig_id, model.id)
            return SimpleNamespace(session_id=sessions[id])

        for api in ("openai-completions", "openai-responses", "anthropic-messages"):
            with (
                self.subTest(protocol=api),
                patch.object(model_background, "resolve_model_route", return_value=(api, "https://provider.invalid/v1")),
                patch.object(model_background, "credential_for_model"),
                patch.object(model_background, "_key", return_value="synthetic"),
                patch.object(common.AgentRun.objects, "get", side_effect=get_run) as lookup,
            ):
                for run in ("a", "a", "b", "c"):
                    options = common.provider_client_options(model, {"agentRunId": run, "sessionId": "forged"})
                    self.assertEqual(options["default_headers"], {"CommandCode-Session-Id": sessions[run]})
                self.assertEqual(model_background._route(model)["headers"], {"CommandCode-Session-Id": "model-test:model"})
                self.assertEqual(model_background._route(model, "session-title")["headers"],
                                 {"CommandCode-Session-Id": "session-title"})
                self.assertEqual(lookup.call_count, 4)

    def test_goat_invalid_session_fails_before_dispatch(self):
        model = self.model("command_code_goat")
        body = {"agentRunId": "run"}
        with patch.object(common.AgentRun.objects, "get") as lookup:
            for value in ("", " ", "a\nb", "中文", "x" * 257, None):
                lookup.return_value = SimpleNamespace(session_id=value)
                with self.subTest(value=value), self.assertRaisesMessage(common.ModelProviderError, "model_session_unavailable"):
                    common.provider_client_options(model, body)
            lookup.return_value = SimpleNamespace(session_id="x" * 256)
            self.assertEqual(common.provider_client_options(model, body)["default_headers"]["CommandCode-Session-Id"],
                             "x" * 256)
            lookup.side_effect = common.AgentRun.DoesNotExist
            with self.assertRaisesMessage(common.ModelProviderError, "model_session_unavailable"):
                common.provider_client_options(model, body)

    def test_go_model_test_uses_a_stable_identity_and_product_user_agent(self):
        expected = {"User-Agent": "CentaerisWorkspace", "x-opencode-session": "model-test:model"}
        self.assertEqual(common.provider_client_options(self.model())["default_headers"], expected)
        self.assertEqual(common.provider_client_options(self.model(), title_session_id="other")["default_headers"], expected)

    def test_go_requests_carry_the_authoritative_session_for_the_run(self):
        with patch.object(common.AgentRun.objects, "get", return_value=SimpleNamespace(session_id="session-owned")) as get:
            options = common.provider_client_options(self.model(), {"agentRunId": "run", "sessionId": "forged"})
        get.assert_called_once_with(id="run", modelConfig_id="model")
        self.assertEqual(options["default_headers"]["x-opencode-session"], "session-owned")

    def test_unrelated_provider_keeps_its_client_headers(self):
        self.assertNotIn("default_headers", common.provider_client_options(self.model("other")))

    def test_new_runs_in_the_same_session_keep_the_routing_identity(self):
        with patch.object(common.AgentRun.objects, "get", return_value=SimpleNamespace(session_id="session-owned")):
            headers = [common.provider_client_options(self.model(), {"agentRunId": run}) for run in ("run-1", "run-2")]
        self.assertEqual(headers[0], headers[1])
        self.assertEqual(headers[0]["default_headers"]["x-opencode-session"], "session-owned")

    def test_missing_authoritative_run_does_not_use_the_test_identity(self):
        with patch.object(common.AgentRun.objects, "get", side_effect=common.AgentRun.DoesNotExist):
            with self.assertRaisesMessage(common.ModelProviderError, "model_session_unavailable"):
                common.provider_client_options(self.model(), {"agentRunId": "missing"})

    def test_caller_cannot_override_the_session_with_a_delegation(self):
        with patch.object(common.AgentRun.objects, "get", return_value=SimpleNamespace(session_id="parent")):
            with self.assertRaisesRegex(common.ModelProviderError, "model_session_unavailable"):
                common.provider_client_options(self.model(), {"agentRunId": "run", "subagentJobId": "child"})
