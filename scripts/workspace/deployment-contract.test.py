"""Compose contract regressions using rendered configuration and synthetic values."""
import json
import importlib.util
import os
import shlex
import shutil
from pathlib import Path
import subprocess
import tempfile
import unittest
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
RETIRED = {
    "KNOWLEDGE_PROCESSOR_IMAGE", "RUNTIME_URL", "API_INTERNAL_URL", "REDIS_URL",
    "POSTGRES_HOST", "POSTGRES_PORT", "STORAGE_ROOT", "PLUGIN_CATALOG_ROOT",
}
REQUIRED_TEST_SECRETS = {
    "DJANGO_SECRET_KEY", "INTERNAL_API_TOKEN", "AGENT_RUN_AUTHORIZATION_SIGNING_KEY",
    "CREDENTIAL_ENCRYPTION_KEY", "POSTGRES_PASSWORD", "BOOTSTRAP_SUPERADMIN_PASSWORD",
    "ARTIFACT_S3_ACCESS_KEY_ID", "ARTIFACT_S3_SECRET_ACCESS_KEY",
    "RUSTFS_ROOT_ACCESS_KEY", "RUSTFS_ROOT_SECRET_KEY",
}
REQUIRED_TEST_UPLOAD_LIMITS = {
    # Synthetic gate inputs, never production defaults.
    "UPLOAD_BODY_MAX_BYTES": "1048576", "UPLOAD_TEMP_MAX_BYTES": "4194304",
    "UPLOAD_MAX_CONCURRENT": "2",
    "WORK_RETURN_AUDIT_INTERVAL_SECONDS": "3600",
}
RESIDENT_LIMIT_DEFAULTS = {
    "RESIDENT_GLOBAL_MEMORY_BYTES": "12884901888",
    "RESIDENT_GLOBAL_CPU_MILLI": "8000",
    "RESIDENT_GLOBAL_PIDS": "8192",
    "RESIDENT_GLOBAL_WORKSPACE_BYTES": "34359738368",
    "RESIDENT_TENANT_MEMORY_BYTES": "12884901888",
    "RESIDENT_TENANT_CPU_MILLI": "4000",
    "RESIDENT_TENANT_PIDS": "2048",
    "RESIDENT_TENANT_WORKSPACE_BYTES": "34359738368",
}
RESIDENT_COUNT_VARIABLES = ("RESIDENT_GLOBAL_COUNT", "RESIDENT_TENANT_COUNT", "RESIDENT_HOST_COUNT")
RESIDENT_HEADROOM_VARIABLES = (
    "RESIDENT_HOST_MEMORY_HEADROOM_BYTES", "RESIDENT_HOST_CPU_HEADROOM_MILLI",
)


def compose_config(*, overlays=(), **overrides):
    values = {}
    for line in (ROOT / ".env.example").read_text().splitlines():
        key, separator, value = line.partition("=")
        if separator and not key.startswith("#"):
            values[key] = value or REQUIRED_TEST_UPLOAD_LIMITS.get(key, "synthetic-test-only" if key in REQUIRED_TEST_SECRETS else "")
    values["CENTAERIS_SOURCE_REVISION"] = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    values.update(overrides)
    env = {k: v for k, v in os.environ.items()
           if k not in values and k not in RETIRED and k not in RESIDENT_HEADROOM_VARIABLES and k not in RESIDENT_COUNT_VARIABLES and k != "RUNTIME_RUNSC_MAX_RUNNING_ENVIRONMENTS"}
    files = [flag for filename in ("docker-compose.yml", *overlays) for flag in ("-f", str(ROOT / filename))]
    with tempfile.TemporaryDirectory(prefix="centaeris-compose-contract-") as temp:
        path = Path(temp) / "synthetic.env"
        path.write_text("\n".join(f"{k}={v}" for k, v in values.items() if v is not None), encoding="utf-8")
        result = subprocess.run(
            ["docker", "compose", "--env-file", str(path), *files,
             "config", "--format", "json"],
            cwd=ROOT, env=env, capture_output=True, text=True, check=True,
        )
    return json.loads(result.stdout)


class DeploymentContractTests(unittest.TestCase):
    def test_material_worker_concurrency(self):
        for setting, expected in ((None, 4), ("", 4), ("2", 2)):
            with self.subTest(setting=setting):
                services = compose_config(MATERIAL_WORKER_CONCURRENCY=setting)["services"]
                self.assertIn(f"--concurrency={expected}", services["material-worker"]["entrypoint"])

    def test_installed_host_helper_path_reaches_runtime_and_read_only_mount(self):
        default = compose_config()["services"]["runtime"]["environment"]
        self.assertTrue(default["ENVIRONMENT_EXECUTION_HELPER"].startswith("/"))
        helper = "/srv/centaeris/host/execution_agent"
        runtime = compose_config(ENVIRONMENT_EXECUTION_HELPER=helper)["services"]["runtime"]
        self.assertEqual(runtime["environment"]["ENVIRONMENT_EXECUTION_HELPER"], helper)
        mount = next(volume for volume in runtime["volumes"] if volume["target"] == helper)
        self.assertEqual(
            (mount["type"], mount["source"], mount["read_only"]),
            ("bind", helper, True),
        )
        with self.assertRaises(subprocess.CalledProcessError) as missing:
            compose_config(ENVIRONMENT_EXECUTION_HELPER=None)
        self.assertIn("ENVIRONMENT_EXECUTION_HELPER", missing.exception.stderr)

    def test_explicit_upload_limits_reach_api_and_gateway_and_missing_inputs_fail(self):
        values = {"UPLOAD_BODY_MAX_BYTES": "2097152", "UPLOAD_TEMP_MAX_BYTES": "8388608",
                  "UPLOAD_MAX_CONCURRENT": "3", "UPLOAD_FILE_MAX_BYTES": "1048576"}
        services = compose_config(**values)["services"]
        for service in ("api", "api-init", "gc"):
            environment = services[service]["environment"]
            for name, value in values.items():
                self.assertEqual(environment[name], value)
            self.assertEqual(environment["UPLOAD_TEMP_ROOT"], "/var/lib/centaeris-upload-temp")
            self.assertTrue(any(mount.get("source") == "upload-temp" and
                                mount.get("target") == environment["UPLOAD_TEMP_ROOT"]
                                for mount in services[service]["volumes"]))
        self.assertEqual(services["web"]["environment"]["UPLOAD_BODY_MAX_BYTES"], "2097152")
        for name in REQUIRED_TEST_UPLOAD_LIMITS:
            with self.subTest(missing=name), self.assertRaises(subprocess.CalledProcessError):
                compose_config(**{name: None})

    def test_upload_settings_parse_explicit_inputs_and_reject_invalid_combinations(self):
        environment = {**os.environ, **compose_config()["services"]["api"]["environment"]}
        environment["PYTHONPATH"] = str(ROOT / "packages/workspace/api")
        probe = (
            "import os,json; from cryptography.fernet import Fernet; "
            "os.environ['CREDENTIAL_ENCRYPTION_KEY']=Fernet.generate_key().decode(); "
            "from api import settings; print(json.dumps([settings.UPLOAD_FILE_MAX_BYTES, "
            "settings.UPLOAD_BODY_MAX_BYTES,settings.UPLOAD_TEMP_MAX_BYTES,settings.UPLOAD_MAX_CONCURRENT]))"
        )
        accepted = subprocess.run([os.sys.executable, "-c", probe], cwd=ROOT,
            env=environment, capture_output=True, text=True)
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertEqual(json.loads(accepted.stdout), [67108864, 1048576, 4194304, 2])
        for name, value in (("UPLOAD_BODY_MAX_BYTES", ""), ("UPLOAD_TEMP_MAX_BYTES", "0"),
                            ("UPLOAD_MAX_CONCURRENT", "-1"), ("UPLOAD_BODY_MAX_BYTES", "invalid"),
                            ("UPLOAD_TEMP_MAX_BYTES", "1048576")):
            with self.subTest(name=name, value=value):
                result = subprocess.run([os.sys.executable, "-c", probe], cwd=ROOT,
                    env={**environment, name: value}, capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(name, result.stderr)

    def test_web_entrypoint_renders_finite_body_cap_and_preserves_nginx_variables(self):
        shell = shutil.which("sh")
        if shell is None and Path("C:/Program Files/Git/bin/bash.exe").is_file():
            shell = "C:/Program Files/Git/bin/bash.exe"
        self.assertIsNotNone(shell, "A POSIX shell is required for the web entrypoint gate")
        with tempfile.TemporaryDirectory(prefix="upload-nginx-gate-") as directory:
            root = Path(directory)
            tools = root / "bin"
            tools.mkdir()
            (tools / "nginx").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            # Execute the real entrypoint with deterministic external programs.
            # The envsubst stub implements its selected-variable contract.
            substitute = r"""import os,re,sys
pattern = r'\$(?:\{([A-Za-z_][A-Za-z_0-9]*)\}|([A-Za-z_][A-Za-z_0-9]*))'
names = {a or b for a,b in re.findall(pattern,sys.argv[1])}
text = sys.stdin.read()
def replace(match):
    name = match[1] or match[2]
    return os.environ.get(name,'') if name in names else match[0]
sys.stdout.write(re.sub(pattern,replace,text))
"""
            (tools / "envsubst").write_text("#!/bin/sh\nexec " + shlex.quote(os.sys.executable.replace("\\", "/"))
                + " -c " + shlex.quote(substitute) + ' "$@"\n', encoding="utf-8")
            for tool in tools.iterdir():
                tool.chmod(0o755)
            template = root / "nginx.template"
            template.write_text((ROOT / "packages/workspace/web/nginx.conf").read_text(encoding="utf-8"), encoding="utf-8")
            output, config = root / "nginx.conf", root / "config.json"
            source = (ROOT / "packages/workspace/web/entrypoint.sh").read_text(encoding="utf-8")
            source = source.replace("/usr/share/nginx/html/config.json", shlex.quote(config.as_posix()))
            source = source.replace("/etc/nginx/upload-boundary.conf.template", shlex.quote(template.as_posix()))
            source = source.replace("/etc/nginx/conf.d/default.conf", shlex.quote(output.as_posix()))
            tool_path = tools.as_posix()
            if len(tool_path) > 1 and tool_path[1] == ":":
                tool_path = "/" + tool_path[0].lower() + tool_path[2:]
            for value in ("4096", "8192", "0", "", "invalid"):
                with self.subTest(value=value):
                    result = subprocess.run([shell, "-c", source], cwd=ROOT,
                        env={**os.environ, "API_BASE_URL": "/", "UPLOAD_BODY_MAX_BYTES": value,
                             "PATH": tool_path + ":" + os.environ.get("PATH", "")}, capture_output=True, text=True)
                    if value in {"4096", "8192"}:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        rendered = output.read_text(encoding="utf-8")
                        self.assertRegex(rendered, r"client_max_body_size\s+" + value + r";")
                        self.assertIn("$scheme", rendered)
                        self.assertIn("$uri", rendered)
                    else:
                        self.assertNotEqual(result.returncode, 0)

    def gc_settings(self, environment, **overrides):
        environment = {**os.environ, **environment}
        for name, value in overrides.items():
            if value is None:
                environment.pop(name, None)
            else:
                environment[name] = value
        environment["PYTHONPATH"] = str(ROOT / "packages" / "workspace" / "api")
        probe = (
            "import json, os; from cryptography.fernet import Fernet; "
            "os.environ['CREDENTIAL_ENCRYPTION_KEY'] = Fernet.generate_key().decode(); "
            "from api import settings; "
            "print(json.dumps({name: getattr(settings, name) for name in "
            "('GC_MAX_CLEANUP_ATTEMPTS', 'GC_RETRY_BASE_SECONDS', 'GC_RETRY_MAX_SECONDS')}))"
        )
        return subprocess.run([os.sys.executable, "-c", probe], cwd=ROOT,
                              env=environment, capture_output=True, text=True)

    def test_gc_defaults_and_overrides_reach_collectors_and_settings(self):
        defaults = {"GC_MAX_CLEANUP_ATTEMPTS": 5, "GC_RETRY_BASE_SECONDS": 86400,
                    "GC_RETRY_MAX_SECONDS": 604800}
        explicit = {"GC_MAX_CLEANUP_ATTEMPTS": 3, "GC_RETRY_BASE_SECONDS": 60,
                    "GC_RETRY_MAX_SECONDS": 120}
        for values, expected in ((dict.fromkeys(defaults), defaults),
                                 ({name: str(value) for name, value in explicit.items()}, explicit)):
            services = compose_config(**values)["services"]
            for service in ("api", "api-init", "gc"):
                with self.subTest(service=service, expected=expected):
                    environment = services[service]["environment"]
                    for name, value in expected.items():
                        self.assertEqual(environment.get(name), str(value))
                    result = self.gc_settings(environment)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(result.stdout), expected)
        result = self.gc_settings(services["gc"]["environment"], **dict.fromkeys(defaults))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), defaults)

    def test_gc_settings_reject_invalid_or_excessive_positive_limits(self):
        environment = compose_config()["services"]["gc"]["environment"]
        maxima = {"GC_MAX_CLEANUP_ATTEMPTS": 100, "GC_RETRY_BASE_SECONDS": 2678400,
                  "GC_RETRY_MAX_SECONDS": 2678400}
        result = self.gc_settings(environment, **{name: str(value) for name, value in maxima.items()})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), maxima)
        for name, maximum in maxima.items():
            for value in ("0", "-1", "", "invalid", str(maximum + 1)):
                with self.subTest(name=name, value=value):
                    rendered = compose_config(**{name: value})["services"]["gc"]["environment"]
                    self.assertEqual(rendered.get(name), value)
                    result = self.gc_settings(environment, **{name: value})
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(name, result.stderr)

    def test_gc_settings_reject_retry_maximum_below_base(self):
        environment = compose_config(GC_RETRY_BASE_SECONDS="120", GC_RETRY_MAX_SECONDS="60")["services"]["gc"]["environment"]
        result = self.gc_settings(environment)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("GC_RETRY_MAX_SECONDS", result.stderr)

    def test_optional_web_origins_preserve_empty_default_and_explicit_override(self):
        for origins in (None, "http://localhost:3100,https://workspace.example.invalid"):
            overrides = {} if origins is None else {"WEB_EXTRA_ORIGINS": origins}
            services = compose_config(**overrides)["services"]
            for service in ("api", "api-init"):
                with self.subTest(origins=origins, service=service):
                    self.assertEqual(services[service]["environment"]["WEB_EXTRA_ORIGINS"], origins or "")

    def test_images_build_from_workspace_without_adjacent_source_contexts(self):
        for name, service in compose_config()["services"].items():
            if "build" in service:
                with self.subTest(service=name):
                    self.assertEqual(Path(service["build"]["context"]).resolve(), ROOT)
                    self.assertFalse(service["build"].get("additional_contexts"))

    def test_all_image_labels_use_the_monorepo_revision(self):
        pin = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        services = compose_config()["services"]
        for name, service in services.items():
            build = service.get("build")
            if build is not None:
                with self.subTest(service=name):
                    self.assertEqual(build["labels"]["io.centaeris.source.revision"], pin)

    def test_long_running_foundation_services_restart_after_engine_recovery(self):
        services = compose_config()["services"]
        for service in ("postgres", "redis", "api"):
            with self.subTest(service=service):
                self.assertEqual(services[service].get("restart"), "unless-stopped")
        for service in ("api-init", "document-processor", "workspace-general"):
            with self.subTest(service=service):
                self.assertEqual(services[service].get("restart"), "no")

    def test_platform_mcp_accepts_runtime_internal_host_without_wildcards(self):
        services = compose_config()["services"]
        host = urlsplit(services["runtime"]["environment"]["API_INTERNAL_URL"]).hostname
        allowed = services["api"]["environment"].get("PLATFORM_MCP_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")
        self.assertIn(host, allowed)
        self.assertEqual(set(allowed), {host, "localhost", "127.0.0.1"})
        self.assertFalse(any("*" in value for value in allowed))

    def test_docker_release_gate_accepts_current_processor_ownership(self):
        config = compose_config()
        def validate(value):
            return subprocess.run([os.sys.executable, str(ROOT / "scripts/workspace/verify-deployment-compose.py")],
                                  input=json.dumps(value), capture_output=True, text=True)
        accepted = validate(config)
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        for name in ("runtime", "web"):
            with self.subTest(missing_image=name):
                image = config["services"][name].pop("image")
                self.assertNotEqual(validate(config).returncode, 0)
                config["services"][name]["image"] = image
        del config["services"]["material-worker"]["depends_on"]["document-processor"]
        self.assertNotEqual(validate(config).returncode, 0)

    def test_workspace_gc_must_share_the_runtime_directory_pool(self):
        config = compose_config(CENTAERIS_WORKSPACE_DIRECTORY_POOL="test-pool")
        command = [os.sys.executable, str(ROOT / "scripts/workspace/verify-deployment-compose.py")]
        def validate():
            return subprocess.run(command, input=json.dumps(config), capture_output=True, text=True)
        self.assertEqual(validate().returncode, 0)
        gc = config["services"]["gc"]
        gc["environment"]["CENTAERIS_WORKSPACE_DIRECTORY_POOL"] = "other-pool"
        self.assertIn("workspace directory pool differs", validate().stderr)
        gc["environment"]["CENTAERIS_WORKSPACE_DIRECTORY_POOL"] = "test-pool"
        gc["volumes"] = [mount for mount in gc["volumes"] if mount["source"] != "workspace-directory"]
        self.assertIn("gc: workspace directory volume differs", validate().stderr)

    def test_material_search_settings_reach_index_writers_and_only_init_imports_legacy_rankings(self):
        routes = {
            "workspace-a": {
                "providerId": "command-code-goat.default",
                "model": "typesafe/jev-1.14.0",
                "credentialProviderId": "provider-test",
            },
            "workspace-b": {
                "providerId": "typesafe.default",
                "model": "jev-1.14.0",
                "apiKey": "synthetic-test-only",
            },
        }
        for overlays in ((), ("docker-compose.prod.yml",)):
            for flag, expected in ((None, "1"), ("0", "0"), ("1", "1")):
                with self.subTest(overlays=overlays, flag=flag):
                    config = json.dumps(routes) if flag == "1" else ""
                    services = compose_config(
                        overlays=overlays, MATERIAL_BM25_ENABLED=flag, MATERIAL_RERANK_CONFIG=config,
                    )["services"]
                    for name in ("api-init", "api", "material-worker"):
                        self.assertEqual(services[name]["environment"]["MATERIAL_BM25_ENABLED"], expected)
                    self.assertEqual(services["api-init"]["environment"]["MATERIAL_RERANK_CONFIG"], config)
                    for name, service in services.items():
                        if name != "api-init":
                            self.assertNotIn("MATERIAL_RERANK_CONFIG", service.get("environment", {}), name)

    def test_material_delivery_uses_one_persistent_broker_for_all_participants(self):
        services = compose_config()["services"]
        broker = services["material-broker"]
        self.assertNotIn("ports", broker)
        self.assertIn("noeviction", broker["command"])
        self.assertTrue(any(volume["source"] == "material-broker-data" and volume["target"] == "/data"
                            for volume in broker["volumes"]))
        urls = {services[name]["environment"]["MATERIAL_BROKER_URL"]
                for name in ("api", "material-worker", "material-scheduler")}
        self.assertEqual(len(urls), 1)
        self.assertEqual(urlsplit(urls.pop()).hostname, "material-broker")

    def test_default_rustfs_scopes_private_storage_to_artifact_consumers(self):
        self.assertIn("rustfs", compose_config()["services"])
        service_values = {
            "ARTIFACT_S3_BUCKET": "artifact-test",
            "ARTIFACT_S3_ACCESS_KEY_ID": "artifact-test-service",
            "ARTIFACT_S3_SECRET_ACCESS_KEY": "artifact-synthetic-secret",
            "RUSTFS_ROOT_ACCESS_KEY": "artifact-test-administrator",
            "RUSTFS_ROOT_SECRET_KEY": "administrator-synthetic-secret",
        }
        overlays = ("docker-compose.prod.yml",)
        config = compose_config(overlays=overlays, **service_values)
        services = config["services"]
        self.assertTrue(config["networks"]["artifact-storage"]["internal"])
        rustfs = services["rustfs"]
        self.assertEqual(set(rustfs["networks"]), {"artifact-storage"})
        self.assertFalse(rustfs.get("ports"))
        self.assertEqual(rustfs["environment"]["RUSTFS_CONSOLE_ENABLE"], "false")
        self.assertEqual(rustfs["volumes"][0]["source"], "artifact-data")
        self.assertEqual(rustfs["volumes"][0]["target"], "/data")
        consumers = {"api", "api-init", "material-worker", "gc"}
        self.assertEqual(
            {name for name, service in services.items() if "ARTIFACT_S3_BUCKET" in service.get("environment", {})},
            consumers,
        )
        for name in consumers:
            with self.subTest(service=name):
                self.assertEqual(set(services[name]["networks"]), {"default", "artifact-storage"})
                environment = services[name]["environment"]
                self.assertEqual(environment["ARTIFACT_S3_ENDPOINT_URL"], "http://rustfs:9000")
                self.assertEqual(environment["ARTIFACT_S3_ACCESS_KEY_ID"], service_values["ARTIFACT_S3_ACCESS_KEY_ID"])
                self.assertNotIn("RUSTFS_SECRET_KEY", environment)
        self.assertEqual(services["api"]["depends_on"]["api-init"]["condition"], "service_completed_successfully")
        self.assertEqual(services["api-init"]["depends_on"]["rustfs"]["condition"], "service_started")

    def test_runtime_compose_starts_without_a_cli_preflight(self):
        runtime = compose_config()["services"]["runtime"]
        self.assertEqual(runtime["entrypoint"], ["runtime_server"])
        self.assertFalse(runtime.get("command"))

    def test_sandbox_and_material_processor_default_to_runsc(self):
        for values in ({}, {"OCI_RUNTIME": None, "MATERIAL_PROCESSOR_RUNTIME": None}):
            services = compose_config(**values)["services"]
            for service, variable in (("runtime", "OCI_RUNTIME"),
                                      ("material-worker", "MATERIAL_PROCESSOR_RUNTIME")):
                with self.subTest(values=values, service=service):
                    self.assertEqual(services[service]["environment"][variable], "runsc")

    def test_sandbox_and_material_processor_runtime_overrides_are_independent(self):
        for sandbox, processor in (("runc", "runsc"), ("runsc", "runc")):
            with self.subTest(sandbox=sandbox, processor=processor):
                services = compose_config(OCI_RUNTIME=sandbox, MATERIAL_PROCESSOR_RUNTIME=processor,
                    RUNTIME_NATIVE_SHARED_ADMISSION="0", RUNTIME_RUNSC_MAX_RUNNING_ENVIRONMENTS="",
                    RUNTIME_RUNSC_IDLE_PAUSE_MS="")["services"]
                self.assertEqual(services["runtime"]["environment"]["RUNTIME_NATIVE_SHARED_ADMISSION"], "0")
                self.assertEqual(services["runtime"]["environment"]["OCI_RUNTIME"], sandbox)
                self.assertEqual(services["material-worker"]["environment"]["MATERIAL_PROCESSOR_RUNTIME"], processor)

    def test_compose_does_not_replace_an_explicit_invalid_runtime(self):
        for value in ("", "RUNSC", "unknown", "runc,runsc"):
            services = compose_config(OCI_RUNTIME=value, MATERIAL_PROCESSOR_RUNTIME=value)["services"]
            for service, variable in (("runtime", "OCI_RUNTIME"),
                                      ("material-worker", "MATERIAL_PROCESSOR_RUNTIME")):
                with self.subTest(value=value, service=service):
                    self.assertEqual(services[service]["environment"][variable], value)

    def test_default_sandbox_resources_reach_authorization_service(self):
        for overrides in ({}, {"RUNTIME_NATIVE_SHARED_ADMISSION": None, "DOCKER_CREATE_CONCURRENCY": None,
                              "RUNTIME_RUNSC_MAX_RUNNING_ENVIRONMENTS": None, "RUNTIME_RUNSC_IDLE_PAUSE_MS": None}):
            services = compose_config(**overrides)["services"]
            self.assertEqual(services["runtime"]["environment"]["RUNTIME_NATIVE_SHARED_ADMISSION"], "1")
            self.assertEqual(services["runtime"]["environment"]["DOCKER_CREATE_CONCURRENCY"], "4")
            self.assertIsNone(services["runtime"]["environment"].get("RUNTIME_RUNSC_MAX_RUNNING_ENVIRONMENTS"))
            self.assertEqual(services["runtime"]["environment"]["RUNTIME_RUNSC_IDLE_PAUSE_MS"], "3000")
            self.assertEqual(services["runtime"]["environment"]["AGENT_RUN_EXECUTION_MODE"], "perRun")
            for service in ("api", "api-init"):
                with self.subTest(service=service, overrides=overrides):
                    environment = services[service]["environment"]
                    self.assertEqual(environment["SANDBOX_CPU_MILLI"], "2000")
                    self.assertEqual(environment["SANDBOX_MEMORY_BYTES"], "8589934592")
                    self.assertEqual(environment["SANDBOX_WORKSPACE_BYTES"], "10737418240")


    def test_runtime_postgres_connection_budgets_reach_runtime(self):
        environment = compose_config()["services"]["runtime"]["environment"]
        self.assertEqual(environment["RUNTIME_POSTGRES_POOL_SIZE"], "10")
        self.assertEqual(environment["RUNTIME_POSTGRES_CONTROL_POOL_SIZE"], "2")
        self.assertEqual(environment["RUNTIME_POSTGRES_CLEANUP_POOL_SIZE"], "2")
        self.assertEqual(environment["RUNTIME_POSTGRES_LISTENER_LIMIT"], "8")
        self.assertEqual(environment["RUNTIME_POSTGRES_CHECKOUT_TIMEOUT_MS"], "5000")
        self.assertEqual(environment["RUNTIME_POSTGRES_CONNECT_TIMEOUT_MS"], "3000")

    def test_resident_limits_keep_finite_defaults_with_example_or_unset_inputs(self):
        documented = {}
        for line in (ROOT / "docs/workspace/reference/Configuration.md").read_text(encoding="utf-8").splitlines():
            columns = [column.strip().strip("`") for column in line.split("|")]
            if len(columns) >= 4 and columns[1] in RESIDENT_LIMIT_DEFAULTS:
                documented[columns[1]] = columns[2]
        self.assertEqual(documented, RESIDENT_LIMIT_DEFAULTS)
        for overrides in ({}, dict.fromkeys(RESIDENT_LIMIT_DEFAULTS)):
            environment = compose_config(**overrides)["services"]["runtime"]["environment"]
            for name, expected in RESIDENT_LIMIT_DEFAULTS.items():
                with self.subTest(unset=bool(overrides), variable=name):
                    self.assertEqual(environment.get(name), expected)

    def test_unset_counts_leave_resource_budgets_and_idle_pause_in_charge(self):
        for overrides in ({}, dict.fromkeys(RESIDENT_COUNT_VARIABLES)):
            environment = compose_config(**overrides)["services"]["runtime"]["environment"]
            for name in (*RESIDENT_COUNT_VARIABLES, "RUNTIME_RUNSC_MAX_RUNNING_ENVIRONMENTS"):
                self.assertIsNone(environment.get(name))
            self.assertEqual(environment["RUNTIME_RUNSC_IDLE_PAUSE_MS"], "3000")

    def test_explicit_resident_limits_reach_runtime(self):
        configured = {name: str(101 + index) for index, name in enumerate((*RESIDENT_LIMIT_DEFAULTS, *RESIDENT_COUNT_VARIABLES, "RUNTIME_RUNSC_MAX_RUNNING_ENVIRONMENTS"))}
        environment = compose_config(**configured)["services"]["runtime"]["environment"]
        for name, expected in configured.items():
            with self.subTest(variable=name):
                self.assertEqual(environment.get(name), expected)

    def test_resident_host_headroom_overrides_reach_runtime(self):
        configured = {
            "RESIDENT_HOST_MEMORY_HEADROOM_BYTES": "1073741824",
            "RESIDENT_HOST_CPU_HEADROOM_MILLI": "250",
        }
        environment = compose_config(**configured)["services"]["runtime"]["environment"]
        for name, expected in configured.items():
            with self.subTest(variable=name):
                self.assertEqual(environment.get(name), expected)

    def test_unset_resident_headroom_preserves_runtime_dynamic_defaults(self):
        environment = compose_config(**dict.fromkeys(RESIDENT_HEADROOM_VARIABLES))["services"]["runtime"]["environment"]
        for name in RESIDENT_HEADROOM_VARIABLES:
            with self.subTest(variable=name):
                # Compose renders unresolved pass-through values as null; this
                # leaves the variable unset in the container, unlike "".
                self.assertIsNone(environment.get(name))

    def test_invalid_resident_values_reach_runtime_without_compose_fallback(self):
        variables = (*RESIDENT_LIMIT_DEFAULTS, *RESIDENT_COUNT_VARIABLES, *RESIDENT_HEADROOM_VARIABLES)
        for value in ("", "0", "-1", "not-an-integer"):
            environment = compose_config(**dict.fromkeys(variables, value))["services"]["runtime"]["environment"]
            for name in variables:
                with self.subTest(variable=name, value=value):
                    self.assertIn(name, environment)
                    self.assertEqual(environment[name], value)

    def test_runtime_ordinary_pool_default_and_overrides_render_in_compose(self):
        for value, expected in ((None, "10"), ("6", "6"), ("10", "10")):
            with self.subTest(configured=value):
                environment = compose_config(RUNTIME_POSTGRES_POOL_SIZE=value)["services"]["runtime"]["environment"]
                self.assertEqual(environment["RUNTIME_POSTGRES_POOL_SIZE"], expected)
                self.assertEqual(environment["RUNTIME_POSTGRES_CONTROL_POOL_SIZE"], "2")

    def test_django_pool_budget_only_reaches_asgi_api(self):
        services = compose_config()["services"]
        self.assertEqual(services["api"]["environment"]["API_POSTGRES_POOL_MAX_SIZE"], "10")
        self.assertEqual(services["api"]["environment"]["POSTGRES_APPLICATION_NAME"], "centaeris-api")
        self.assertEqual(
            compose_config(API_POSTGRES_POOL_MAX_SIZE="0")["services"]["api"]["environment"]["API_POSTGRES_POOL_MAX_SIZE"],
            "0",
        )
        for service in ("api-init", "material-worker", "material-scheduler", "title-worker", "gc", "mail-sender"):
            with self.subTest(service=service):
                self.assertNotIn("API_POSTGRES_POOL_MAX_SIZE", services[service]["environment"])
                self.assertNotEqual(services[service]["environment"]["POSTGRES_APPLICATION_NAME"], "centaeris-api")
        self.assertNotIn("POSTGRES_HOST", services["platform-reconciler"]["environment"])
        self.assertNotIn("DATABASE_URL", services["platform-reconciler"]["environment"])

    def test_api_pool_default_and_explicit_overrides_render_in_compose(self):
        for value, expected in ((None, "10"), ("", "10"), ("0", "0"), ("6", "6"), ("10", "10")):
            with self.subTest(configured=value):
                rendered = compose_config(API_POSTGRES_POOL_MAX_SIZE=value)
                self.assertEqual(rendered["services"]["api"]["environment"]["API_POSTGRES_POOL_MAX_SIZE"], expected)

    def test_django_pool_settings_follow_the_api_deployment_budget(self):
        probe = (
            "import os; from api.settings import DATABASES; "
            "db = DATABASES['default']; "
            "size = int(os.environ.get('API_POSTGRES_POOL_MAX_SIZE', '0')); "
            "assert db['CONN_MAX_AGE'] == 0; "
            "assert (db['OPTIONS'].get('pool') == "
            "({'min_size': 0, 'max_size': size, 'timeout': 5} if size else None))"
        )
        for service, override in (("api", None), ("api", "0"), ("api", "6"), ("api-init", None)):
            with self.subTest(service=service, pool_size=override):
                environment = {
                    **os.environ,
                    **compose_config()["services"][service]["environment"],
                }
                if service != "api":
                    environment.pop("API_POSTGRES_POOL_MAX_SIZE", None)
                elif override is not None:
                    environment["API_POSTGRES_POOL_MAX_SIZE"] = override
                environment["CREDENTIAL_ENCRYPTION_KEY"] = (
                    "z5wA0vTzQGNG2LkVbNqnd3CPnGds4M8Xqy9lXgkqfZI="
                )
                environment["PYTHONPATH"] = str(ROOT / "packages" / "workspace" / "api")
                result = subprocess.run(
                    [os.sys.executable, "-c", probe],
                    cwd=ROOT, env=environment, capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_processor_build_extra_follows_exact_device(self):
        command = [os.sys.executable, str(ROOT / "packages/workspace/documents/processor_build_extra.py")]
        for device, extra in (("cpu", "cpu"), ("gpu:0", "gpu")):
            result = subprocess.run([*command, device], capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout.strip(), extra)
        for device in ("gpu", "gpu:1", "CPU", ""):
            self.assertNotEqual(subprocess.run([*command, device], capture_output=True).returncode, 0)

    def test_image_gate_rejects_existing_wrong_image_and_device(self):
        spec = importlib.util.spec_from_file_location("image_gate", ROOT / "scripts/workspace/verify-deployment-images.py")
        gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gate)
        config = compose_config()
        services = config["services"]
        processor_ref = services["document-processor"]["image"]
        general_ref = services["workspace-general"]["image"]
        images = {
            processor_ref: {"Id": "sha256:processor", "Config": {"Env": ["CENTAERIS_PROCESSOR_DEVICE=cpu"]}},
            general_ref: {"Id": "sha256:general"},
            "old-but-present:tag": {"Id": "sha256:old"},
        }
        gate.verify_images(config, images.__getitem__)
        services["material-worker"]["environment"]["MATERIAL_PROCESSOR_IMAGE"] = "old-but-present:tag"
        with self.assertRaisesRegex(ValueError, "different image"):
            gate.verify_images(config, images.__getitem__)
        services["material-worker"]["environment"]["MATERIAL_PROCESSOR_IMAGE"] = processor_ref
        services["material-worker"]["environment"]["MATERIAL_PROCESSOR_DEVICE"] = "gpu:0"
        with self.assertRaisesRegex(ValueError, "built device differs"):
            gate.verify_images(config, images.__getitem__)

    def test_processor_build_and_material_worker_have_one_identity(self):
        for device in ("cpu", "gpu:0"):
            with self.subTest(device=device):
                config = compose_config(KNOWLEDGE_PROCESSOR_DEVICE=device,
                                        KNOWLEDGE_PROCESSOR_IMAGE="stale-image:old")
                processor = config["services"]["document-processor"]
                runtime = config["services"]["material-worker"]["environment"]
                self.assertEqual(processor["image"], runtime["MATERIAL_PROCESSOR_IMAGE"])
                self.assertNotEqual(runtime["MATERIAL_PROCESSOR_IMAGE"], "stale-image:old")
                self.assertEqual(processor["build"]["args"]["PROCESSOR_DEVICE"], device)
                self.assertEqual(runtime["MATERIAL_PROCESSOR_DEVICE"], device)

    def test_runtime_port_change_reaches_api_and_platform_client_uses_api(self):
        services = compose_config(RUNTIME_PORT="9100")["services"]
        runtime_url = f"http://runtime:{services['runtime']['environment']['RUNTIME_PORT']}"
        self.assertEqual(services["api"]["environment"]["RUNTIME_URL"], runtime_url)
        self.assertEqual(services["platform-reconciler"]["environment"]["API_INTERNAL_URL"], "http://api:8000")

    def test_compose_paths_remain_on_shared_named_volumes(self):
        services = compose_config(STORAGE_ROOT="/wrong/storage", PLUGIN_CATALOG_ROOT="/wrong/plugins")["services"]
        for name, variable, volume in [
            ("api", "STORAGE_ROOT", "storage-data"),
            ("gc", "STORAGE_ROOT", "storage-data"),
            ("api", "PLUGIN_CATALOG_ROOT", "plugin-data"),
            ("api-init", "PLUGIN_CATALOG_ROOT", "plugin-data"),
        ]:
            with self.subTest(service=name, variable=variable):
                service = services[name]
                mount = next(v for v in service["volumes"] if v["source"] == volume)
                self.assertEqual(service["environment"][variable], mount["target"])
        runtime_plugin = next(v for v in services["runtime"]["volumes"] if v["source"] == "plugin-data")
        self.assertTrue(runtime_plugin["read_only"])
        self.assertEqual(runtime_plugin["target"], services["api"]["environment"]["PLUGIN_CATALOG_ROOT"])

    def test_bundled_service_addresses_cannot_split(self):
        services = compose_config(API_INTERNAL_URL="http://wrong:1", REDIS_URL="redis://wrong:1",
                                  POSTGRES_HOST="wrong", POSTGRES_PORT="9999")["services"]
        for name in ("runtime", "platform-reconciler"):
            self.assertEqual(services[name]["environment"]["API_INTERNAL_URL"], "http://api:8000")
        for name in ("api", "runtime"):
            self.assertEqual(services[name]["environment"]["REDIS_URL"], "redis://redis:6379/0")
        self.assertEqual(services["api"]["environment"]["POSTGRES_HOST"], "postgres")
        self.assertEqual(services["api"]["environment"]["POSTGRES_PORT"], "5432")
        self.assertIn("@postgres:5432/", services["runtime"]["environment"]["DATABASE_URL"])

    def test_api_drops_capabilities_and_blocks_privilege_gain(self):
        api = compose_config()["services"]["api"]
        self.assertEqual(api.get("cap_drop"), ["ALL"])
        self.assertIn("no-new-privileges:true", api.get("security_opt", []))

    def test_only_execution_services_mount_docker_socket(self):
        services = compose_config()["services"]
        holders = [name for name, service in services.items()
                   if any(v.get("source") == "/var/run/docker.sock" for v in service.get("volumes", []))]
        self.assertEqual(set(holders), {"runtime", "material-worker"})


if __name__ == "__main__":
    unittest.main()
