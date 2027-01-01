"""Isolated fixture setup uses registered workspace API routes and explicit workload IDs."""
from contextlib import redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "perf" / "harness"))
import bootstrap
import control
import pool_workload
import transcript_capture_validation


class FixtureReady(Exception):
    """The transcript scenario has finished initialization and submitted its Run."""


class FixtureClient(pool_workload.Client):
    def __init__(self):
        super().__init__([])
        self.calls = []
        self.workspaces = [{"id": "synthetic-workspace", "role": "owner"}]

    def call(self, method, path, payload=None, **_kwargs):
        self.calls.append((method, path, payload))
        responses = {
            ("GET", "/api/csrf"): {"csrfToken": "synthetic-csrf"},
            ("POST", "/api/login"): {"user": {"id": "synthetic-owner"}},
            ("POST", "/api/workspaces/synthetic-workspace/model-providers"): {"provider": {"id": "synthetic-provider"}},
            ("POST", "/api/workspaces/synthetic-workspace/models"): {"model": {"id": "synthetic-model"}},
            ("GET", "/api/workspaces"): {"workspaces": self.workspaces},
            ("POST", "/api/workspaces/synthetic-workspace/sessions/new/messages"): {
                "sessionId": "synthetic-session", "agentRunId": "synthetic-run"},
        }
        return responses[(method, path)]

    def observe(self, accepted, *_args):
        if accepted != {"sessionId": "synthetic-session", "agentRunId": "synthetic-run"}:
            raise AssertionError("scenario did not retain the accepted Run identity")
        raise FixtureReady()


class FixtureInitializationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Use real Django registration without connecting to PostgreSQL, Docker
        # or HTTP. The harness gate can run from a stdlib-only Python interpreter.
        python = ([sys.executable] if importlib.util.find_spec("django") else
                  ["uv", "run", "--frozen", "--package", "api", "python"])
        result = subprocess.run([*python, "-c",
            "import django,json; django.setup(); "
            "from django.core.management import get_commands; "
            "from api.ninja_api import api; "
            "posts = [path for path, verbs in api.get_openapi_schema()['paths'].items() if 'post' in verbs]; "
            "print(json.dumps([sorted(get_commands()), posts]))"],
            cwd=ROOT / "packages" / "workspace" / "api", check=True, capture_output=True, text=True,
            env={**os.environ, "DJANGO_SETTINGS_MODULE": "api.migration_test_settings"}, timeout=60)
        cls.commands, posts = json.loads(result.stdout)
        for resource in ("model-providers", "models"):
            path = "/api/workspaces/{workspace_id}/" + resource
            if path not in posts:
                raise AssertionError(f"missing POST {path}")

    def registered_command(self, args, **_kwargs):
        if "manage.py" not in args:
            raise AssertionError("unexpected external command while initializing fixture")
        command = args[args.index("manage.py") + 1]
        self.assertIn(command, self.commands, "fixture dispatched an unavailable Django management command")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    def stack(self):
        stack = unittest.mock.Mock()
        stack.values = {"BOOTSTRAP_SUPERADMIN_EMAIL": "synthetic@localhost.invalid",
                        "BOOTSTRAP_SUPERADMIN_PASSWORD": "synthetic-fixture-password"}
        stack.compose.side_effect = self.registered_command
        stack.quiet.return_value = True
        stack.manifest.return_value = {"project": "synthetic-fixture"}
        return stack

    def assert_fixture(self, client, model_name, *, submitted):
        providers = [payload for method, path, payload in client.calls
                     if method == "POST" and path == "/api/workspaces/synthetic-workspace/model-providers"]
        models = [payload for method, path, payload in client.calls
                  if method == "POST" and path == "/api/workspaces/synthetic-workspace/models"]
        self.assertEqual(len(providers), 1)
        self.assertEqual(providers[0]["apiBase"], "https://mock-model:9999/v1")
        self.assertEqual(len(models), 1)
        self.assertEqual(models[0]["providerId"], "synthetic-provider")
        self.assertEqual(models[0]["modelName"], model_name)
        self.assertEqual(models[0]["access"], {
            "chat": {"allMembers": True, "groupIds": []},
            "title": {"allMembers": False, "groupIds": []},
        })
        self.assertLess(client.calls.index(("GET", "/api/workspaces", None)),
                        client.calls.index(("POST", "/api/workspaces/synthetic-workspace/model-providers", providers[0])))
        if submitted:
            messages = [payload for method, path, payload in client.calls
                        if method == "POST" and path.endswith("/sessions/new/messages")]
            self.assertEqual(len(messages), 1)
            self.assertEqual(messages[0]["modelConfigRef"], "synthetic-model")
            self.assertEqual(messages[0]["attachmentRefs"], [])
            self.assertTrue(messages[0]["operationId"])

    def test_smoke_initializes_model_and_completes_synthetic_run(self):
        client = FixtureClient()
        stream = io.BytesIO(b'data: {"event":{"type":"agent_run_completed"}}\n')
        with patch.object(bootstrap, "PASSWORD", "synthetic-fixture-password"), \
                patch.object(bootstrap, "Client", return_value=client), \
                patch.object(bootstrap.subprocess, "run", side_effect=self.registered_command), \
                patch.object(client.opener, "open", return_value=stream), \
                redirect_stdout(io.StringIO()):
            bootstrap.main()
        self.assert_fixture(client, "perf-instant", submitted=True)

    def test_ambiguous_or_unowned_workspace_does_not_create_a_provider(self):
        owned = {"id": "one", "role": "owner"}
        for workspaces in ([], [owned, {"id": "two", "role": "owner"}], [{"id": "three", "role": "member"}]):
            with self.subTest(workspaces=workspaces):
                client = FixtureClient()
                client.workspaces = workspaces
                with self.assertRaisesRegex(RuntimeError, "one owned workspace"):
                    pool_workload.setup(self.stack(), client)
                self.assertEqual(client.calls[-1], ("GET", "/api/workspaces", None))

    def test_load_passes_only_fresh_short_target_to_k6(self):
        stack = self.stack()
        stack.env_file = Path("/test.env")
        stack.sample.return_value = []
        row = {"id": "run", "status": "completed", "createdAt": "2026-01-01T00:00:00Z",
               "completedAt": "2026-01-01T00:00:01Z"}
        stack.sql.side_effect = lambda sql: json.dumps([row]) if "json_agg" in sql else "{}"
        client = FixtureClient()
        ambient = {"PERF_WORKSPACE_ID": "foreign", "PERF_MODEL_REFS": '{"short":"foreign"}',
                   "PERF_OTHER": "unrelated", "API_BASE": "https://example.invalid"}

        def launch(command, *, env, stdout, **_kwargs):
            self.assertEqual(env["API_BASE"], "http://localhost:18000")
            self.assertEqual(env["PERF_WORKSPACE_ID"], "synthetic-workspace")
            self.assertEqual(json.loads(env["PERF_MODEL_REFS"]), {"short": "synthetic-model"})
            self.assertNotIn("PERF_OTHER", env)
            stdout.write("accepted run run session session\n")
            summary = Path(command[command.index("--summary-export") + 1])
            summary.write_text(json.dumps({"metrics": {"run_arrival_runs_accepted": {"count": 1}}}))
            process = unittest.mock.Mock(returncode=0)
            process.poll.return_value = 0
            return process

        with (tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, ambient),
              patch.object(control.pool_workload, "Client", return_value=client) as connect,
              patch.object(control.subprocess, "check_output", return_value="a" * 40),
              patch.object(control.subprocess, "Popen", side_effect=launch) as k6,
              patch.object(control, "run", return_value="k6")):
            control.load(stack, Path(temporary), 60, 1)
            connect.assert_called_once_with([], api_base="http://localhost:18000")
            k6.assert_called_once()
            self.assertTrue(json.loads((Path(temporary) / "outcome.json").read_text())["valid"])
        self.assert_fixture(client, "perf-instant", submitted=False)

    def test_pool_initialization_returns_workspace_and_model(self):
        client = FixtureClient()
        self.assertEqual(pool_workload.setup(self.stack(), client),
                         ("synthetic-workspace", "synthetic-model"))
        self.assert_fixture(client, "perf-paced", submitted=False)

    def test_transcript_initialization_reaches_accepted_run(self):
        client = FixtureClient()
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(transcript_capture_validation.control, "Stack", return_value=self.stack()), \
                patch.object(transcript_capture_validation, "Client", return_value=client):
            output = Path(temporary) / "evidence"
            with self.assertRaises(FixtureReady):
                transcript_capture_validation.main(output)
            report = json.loads((output / "report.json").read_text())
        self.assertEqual(report["accepted"], {"sessionId": "synthetic-session", "agentRunId": "synthetic-run"})
        self.assert_fixture(client, "perf-transcript-capture", submitted=True)


if __name__ == "__main__":
    unittest.main()
