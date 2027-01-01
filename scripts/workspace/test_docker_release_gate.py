"""Exercise the disposable Docker gate with a command recorder."""
from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
MOCK_DOCKER = r'''
import json, os, pathlib, sys, tempfile
args = sys.argv[1:]
if args[0] == "mktemp":
    if "-d" in args:
        path = tempfile.mkdtemp(prefix="owned-gate-", dir=os.environ["GATE_FIXTURE_BASE"])
    else:
        handle, path = tempfile.mkstemp(prefix="owned-gate-", dir=os.environ["GATE_FIXTURE_BASE"])
        os.close(handle)
    print(pathlib.Path(path).as_posix())
    raise SystemExit
endpoint = "unix:///var/run/docker.sock"
explicit_host = args[0] == "--host"
if explicit_host:
    endpoint, args = args[1], args[2:]
event = {"args": args, "endpoint": endpoint, "childHost": os.environ.get("DOCKER_HOST")}
def record():
    with open(os.environ["GATE_CALLS"], "a") as log:
        log.write(json.dumps(event) + "\n")
if args[0] == "compose":
    env_path = pathlib.Path(args[args.index("--env-file") + 1])
    values = dict(line.split("=", 1) for line in env_path.read_text().splitlines() if "=" in line and not line.startswith("#"))
    args = args[args.index("--env-file") + 2:]
    event["action"] = args[0]
    record()
    if args[0] == "config":
        if "--format" in args:
            names = ["api", "document-processor", "postgres", "web"]
            services = {name: {"build": {"context": os.environ["GATE_WORKSPACE_ROOT"]}, "image": "built-" + name} for name in names}
            services["document-processor"]["runtime"] = "runc"
            services["material-worker"] = {"depends_on": {"document-processor": {}}}
            services["rustfs"] = {}
            services["api-init"] = {"depends_on": {"rustfs": {"condition": "service_started"}}}
            volume_names = (
                "artifact-data", "material-broker-data", "plugin-data",
                "postgres-data", "storage-data", "upload-temp", "workspace-directory",
            )
            volumes = {name: {"name": "centaeris-workspace_" + name} for name in volume_names}
            root = "/var/lib/centaeris-workspace-directory"
            services["gc"] = {}
            for name in ("api", "gc"):
                services[name]["environment"] = {
                    "CENTAERIS_WORKSPACE_DIRECTORY_ROOT": root,
                    "CENTAERIS_WORKSPACE_DIRECTORY_POOL": values.get("CENTAERIS_WORKSPACE_DIRECTORY_POOL", ""),
                }
                services[name]["volumes"] = [
                    {"type": "volume", "source": "workspace-directory", "target": root}
                ]
            services["chat-worker"] = {
                "image": "built-api", "entrypoint": ["python", "manage.py", "run_chat_worker"],
                "cap_drop": ["ALL"], "security_opt": ["no-new-privileges:true"], "volumes": [],
                "depends_on": {"api-init": {"condition": "service_completed_successfully"}},
            }
            print(json.dumps({"name": "centaeris-workspace", "services": services, "volumes": volumes}))
    elif args[0] == "run" and "--check-isolation" in args:
        print("failed" if os.environ["GATE_FAIL"] == "conversion" else "verified")
    elif args[0] == "images":
        print("built-" + args[-1])
    elif args[0] == "up" and args[-1] != "rustfs":
        if os.environ["GATE_FAIL"] == "startup":
            raise SystemExit(42)
    elif args[0] == "build" and args[-1] == os.environ["GATE_FAIL"]:
        raise SystemExit(23)
    elif args[0] == "ps" and "--status" in args:
        print("postgres\nredis\nrustfs\napi\nchat-worker\nmaterial-broker\nmaterial-worker\nmaterial-scheduler\ntitle-worker\nweb")
else:
    event["action"] = args[0]
    record()
    fail = os.environ["GATE_FAIL"]
    if args[0] == "info":
        assert args == ["info", "--format", "{{.ID}}"]
        print("unrelated-daemon" if fail == "remote" and explicit_host else "fixture-daemon")
    elif args[0] in ("ps", "volume", "network") and fail == args[0]:
        print("centaeris-workspace_existing")
    elif args[:2] == ["image", "inspect"]:
        if fail == "image-missing":
            print("image reference does not exist", file=sys.stderr)
            raise SystemExit(67)
        if "{{.Id}}" in args:
            calls = pathlib.Path(os.environ["GATE_CALLS"]).read_text().splitlines()
            count = sum(json.loads(line)["args"] == args for line in calls)
            changed = fail == "image-mismatch" and count > 1
            print("sha256:" + ("b" if changed else "a") * 64)
            raise SystemExit
        print("AGPL-3.0-only" if "licenses" in args[args.index("--format") + 1] else "fixture-revision")
'''


@unittest.skipIf(os.name == "nt", "release gate requires a Linux runner")
class DockerGateTests(unittest.TestCase):
    def _run_release_gate(self, fail=""):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            stub = base / "docker.py"
            stub.write_text(MOCK_DOCKER)
            calls = base / "calls.jsonl"
            sentinel = base / "keep.txt"
            sentinel.write_text("unrelated")
            environment = base / "bash-env"
            environment.write_text('''python3() {
    if [[ "${1:-}" == "scripts/workspace/verify-deployment-images.py" ]]; then cat >/dev/null; return; fi
    "$GATE_PYTHON" "$@"
}
docker() { python3 "$GATE_DOCKER" "$@"; }
sudo() { echo "the Docker gate must not start privileged host programs" >&2; return 75; }
mktemp() { python3 "$GATE_DOCKER" mktemp "$@"; }
node() { printf '%s\\n' fixture-revision; }
''')
            workspace = subprocess.run(["bash", "-c", "pwd"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()
            result = subprocess.run(["bash", "scripts/workspace/docker-release-gate.sh"], cwd=ROOT,
                                    env={**os.environ, "BASH_ENV": environment.as_posix(),
                                         "CENTAERIS_CI_DESTRUCTIVE_DOCKER": "1", "GATE_FAIL": fail,
                                         "GATE_PYTHON": Path(sys.executable).as_posix(), "GATE_DOCKER": stub.as_posix(),
                                         "GATE_FIXTURE_BASE": base.as_posix(), "GATE_CALLS": calls.as_posix(),
                                         "GATE_WORKSPACE_ROOT": workspace},
                                    capture_output=True, text=True)
            events = [json.loads(line) for line in calls.read_text().splitlines()]
            self.assertEqual(sentinel.read_text(), "unrelated")
            self.assertFalse(any(path.is_dir() for path in base.iterdir()), "all owned fixture directories must be removed")
            return result, events

    def test_release_gate_starts_one_chat_worker_and_probes_the_node_process(self):
        result, events = self._run_release_gate()
        self.assertEqual(result.returncode, 0, result.stderr)
        actions = [event["action"] for event in events]
        self.assertLess(actions.index("config"), actions.index("build"))
        rustfs_started, started, *_ = [event for event in events if event["action"] == "up"]
        probe, bucket_init = [event for event in events if event["action"] == "run" and event["args"][0] == "compose"]
        self.assertIn("material-worker", probe["args"])
        self.assertIn("initialize_material_processor", probe["args"])
        self.assertIn("--check-isolation", probe["args"])
        self.assertLess(events.index(probe), events.index(rustfs_started))
        self.assertEqual(rustfs_started["args"][-1], "rustfs")
        self.assertEqual(bucket_init["args"][-3:], [
            "api-init", "/app/scripts/workspace/verify-api-deployment.py", "prepare-artifact-bucket",
        ])
        self.assertLess(events.index(rustfs_started), events.index(bucket_init))
        self.assertLess(events.index(bucket_init), events.index(started))
        self.assertIn("--no-build", started["args"])
        self.assertIn("material-worker", started["args"])
        self.assertTrue(any(event["action"] == "ps" and "--status" in event["args"] for event in events))
        self.assertEqual(started["args"].count("chat-worker"), 1)
        self.assertNotIn("runtime", started["args"])
        self.assertNotIn("platform-reconciler", started["args"])
        self.assertFalse({"create", "cp"} & set(actions))
        self.assertTrue(any(event["args"][-3:] == [
            "chat-worker", "python", "/app/scripts/workspace/distribution/check_chat_worker.py",
        ] for event in events))

    def test_release_gate_cleans_only_the_disposable_project_on_startup_failure(self):
        result, events = self._run_release_gate("startup")
        self.assertEqual(result.returncode, 42, result.stderr)
        self.assertEqual(sum(event["action"] == "down" for event in events), 1)
        self.assertFalse(any(event["action"] == "rm" for event in events))

    def test_deployment_builds_one_image_at_a_time_and_stops_on_failure(self):
        for fail in ("", "api"):
            with self.subTest(fail=fail):
                result, events = self._run_release_gate(fail)
                builds = [event for event in events if event["action"] == "build" and event["args"][0] == "compose"]
                built = [event["args"][-1] for event in builds]
                self.assertTrue(built)
                self.assertEqual(built[0], "postgres")
                self.assertEqual(len(built), len(set(built)))
                for event in builds:
                    args = event["args"]
                    self.assertEqual(args[args.index("--parallel") + 1], "1")
                    self.assertEqual(event["endpoint"], "unix:///var/run/docker.sock")
                    self.assertEqual(event["childHost"], "unix:///var/run/docker.sock",
                                     "Compose's Bake child must inherit the local endpoint")
                if fail:
                    self.assertEqual(result.returncode, 23, result.stderr)
                    self.assertEqual(built[-1], fail)
                    self.assertFalse(any(event["action"] == "up" for event in events))
                    self.assertEqual(sum(event["action"] == "down" for event in events), 1)
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertTrue(any(event["action"] == "up" for event in events))
                    self.assertFalse(any(event["args"][:2] in (["image", "save"], ["image", "load"])
                                         for event in events))

    def test_reject_foreign_daemon_and_existing_resources_without_cleanup(self):
        for fail in ("remote", "ps", "network", "volume"):
            with self.subTest(fail=fail):
                result, events = self._run_release_gate(fail)
                self.assertEqual(result.returncode, 69 if fail == "remote" else 65, result.stderr)
                self.assertFalse(any(event["action"] in {"build", "run", "up", "down"} for event in events))

    def test_invalid_images_and_failed_conversion_prevent_startup(self):
        for fail, code in (("image-mismatch", 66), ("image-missing", 67), ("conversion", 1)):
            with self.subTest(fail=fail):
                result, events = self._run_release_gate(fail)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertFalse(any(event["action"] == "up" for event in events))

    def test_gate_requires_disposable_runner_authorization(self):
        result = subprocess.run(["bash", "scripts/workspace/docker-release-gate.sh"], cwd=ROOT,
                                env={**os.environ, "CENTAERIS_CI_DESTRUCTIVE_DOCKER": "0"},
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 64)
        self.assertIn("explicitly disposable", result.stderr)


if __name__ == "__main__":
    unittest.main()
