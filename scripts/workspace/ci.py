"""Portable Workspace CI; TEST_POSTGRES_* must select a disposable test database."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
BACKEND_STAGES = ("Contracts", "ApiPostgres", "Support")
STAGES = ("All", "Rust", "Web", *BACKEND_STAGES)


def run(label, args, capture=False):
    print(f"==> {label}", flush=True)
    env = {**os.environ, "CARGO_BUILD_JOBS": os.environ.get("CARGO_BUILD_JOBS", "2")}
    if args[:2] == ["docker", "compose"]:
        env["CENTAERIS_SOURCE_REVISION"] = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        # Synthetic source-gate inputs only; deployments still choose each budget.
        env.setdefault("UPLOAD_BODY_MAX_BYTES", "1048576")
        env.setdefault("UPLOAD_TEMP_MAX_BYTES", "4194304")
        env.setdefault("UPLOAD_MAX_CONCURRENT", "2")
        env.setdefault("WORK_RETURN_AUDIT_INTERVAL_SECONDS", "3600")
    if os.name == "nt":
        bash = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Git/bin/bash.exe"
        if not bash.is_file():
            raise RuntimeError(f"Git Bash is required: {bash}")
        env["PATH"] = str(bash.parent) + os.pathsep + env["PATH"]
        env["CENTAERIS_TEST_BASH_PATH"] = str(bash)
        env["COMSPEC"] = str(Path(os.environ["SystemRoot"]) / "System32/cmd.exe")
    result = subprocess.run(args, cwd=ROOT, env=env, check=True, text=True, encoding="utf-8",
                            stdout=subprocess.PIPE if capture else None)
    return result.stdout or ""


def main(skip_frontend_tests=False, stage="All", api_part=None):
    if api_part and (stage != "ApiPostgres" or api_part not in ("regular", "migrations")):
        raise ValueError("Select regular or migrations only for ApiPostgres")
    if stage not in STAGES:
        raise ValueError(f"Unknown hosted gate stage: {stage}")
    py = sys.executable
    pnpm = "pnpm.cmd" if os.name == "nt" else "pnpm"
    api = ["uv", "run", "--frozen", "--package", "api", "python"]
    django = [*api, "scripts/workspace/python_test_gate.py", "api"]
    if api_part:
        django.extend(["--api-part", api_part])
    gates = [
        ("Portable CI behavior", [py, "-B", "scripts/workspace/test_ci.py"]),
        ("Product version parity", [py, "-B", "scripts/workspace/test_product_version.py"]),
        ("Workspace source revision", ["node", "--test", "scripts/workspace/source-revision.test.mjs"]),
        ("Rust toolchain consistency", ["node", "--test", "scripts/workspace/rust-toolchain.test.mjs"]),
        ("Transcript exporter cache isolation", [py, "-B", "scripts/workspace/test_transcript_schema.py"]),
        ("Transcript generated contract", [py, "scripts/workspace/transcript-schema.py", "--check"]),
        ("Retired Workspace routes", [*api, "packages/workspace/api/manage.py", "test",
            "app_core.test_http_modernization.RetiredRouteTests", "--noinput",
            "--settings=api.migration_test_settings"]),
        ("Identity rule generator dependencies",
         [pnpm, "--filter", "@centaeris/identity-rules", "install", "--frozen-lockfile"]),
        ("Identity rule OpenAPI contract", [*api, "scripts/workspace/identity-rules/generate.py", "--check"]),
        ("Deployment identity contracts", [*api, "scripts/workspace/deployment-contract.test.py"]),
        ("Python discovery gate regressions", [py, "scripts/workspace/python_test_gate.py", "gate"]),
        ("Historical workload evidence", [py, "-m", "unittest", "discover", "-s", "scripts/workspace/retained_acceptance", "-p", "test_*.py"]),
        ("Performance harness isolation", [py, "-m", "unittest", "discover", "-s", "perf/tests", "-v"]),
        ("Performance workload metrics", ["node", "--test", "perf/tests/k6-metrics.test.mjs"]),
        ("Presentation delivery scenario", ["node", "--test", "perf/tests/presentation-delivery.test.mjs"]),
        ("Document processor tests", ["uv", "run", "--frozen", "--package", "centaeris-document-processor", "python", "scripts/workspace/python_test_gate.py", "document_processor"]),
        ("Django migration drift", [*api, "packages/workspace/api/manage.py", "makemigrations", "--check", "--dry-run", "--settings=api.migration_test_settings", "--skip-checks"]),
        ("Django PostgreSQL suite", django),
        ("Node install", [pnpm, "install", "--frozen-lockfile"]),
        ("Performance artifact validation", ["node", "--test", "scripts/workspace/performance-eval-artifact.test.mjs"]),
        ("Chat worker unit tests", [pnpm, "--filter", "@centaeris/agent-worker", "run", "test"]),
        ("Shared frontend types", [pnpm, "--filter", "@centaeris/ui", "run", "typecheck"]),
        ("Web production validation", [pnpm, "--filter", "web", "run", "build"]),
    ]
    if not skip_frontend_tests:
        gates.append(("Web unit tests", [pnpm, "--filter", "web", "run", "test:unit"]))
        gates.append(("Web component interactions", [pnpm, "--filter", "web", "run", "test:components"]))
    manifest = ["--locked", "--manifest-path", "packages/workspace/installer/Cargo.toml"]
    rust_gates = [
        ("Installer check", ["cargo", "check", *manifest]),
        ("Installer lint", ["cargo", "clippy", *manifest, "--all-targets", "--", "-D", "warnings"]),
        ("Installer tests", ["cargo", "test", *manifest]),
    ]
    rust_labels = {"Workspace source revision", "Rust toolchain consistency",
                   "Transcript exporter cache isolation", "Transcript generated contract"}
    web_labels = {"Node install", "Chat worker unit tests", "Shared frontend types", "Web production validation",
                  "Web unit tests", "Web component interactions"}
    backend_labels = {
        "Contracts": {"Portable CI behavior", "Product version parity", "Deployment identity contracts",
                      "Django migration drift", "Retired Workspace routes", "Identity rule generator dependencies",
                      "Identity rule OpenAPI contract"},
        "ApiPostgres": {"Django PostgreSQL suite"},
        "Support": {"Python discovery gate regressions",
                    "Historical workload evidence", "Performance harness isolation", "Performance workload metrics",
                    "Presentation delivery scenario",
                    "Document processor tests", "Performance artifact validation"},
    }
    if stage == "Rust":
        gates = [gate for gate in gates if gate[0] in rust_labels] + rust_gates
    elif stage == "Web":
        gates = [gate for gate in gates if gate[0] in web_labels]
    elif stage in BACKEND_STAGES:
        gates = [gate for gate in gates if gate[0] in backend_labels[stage]]
    else:
        gates = gates[:4] + rust_gates + gates[4:]
    failures = []
    for label, args in gates:
        started = time.monotonic()
        try:
            run(label, args)
        except (subprocess.CalledProcessError, OSError) as error:
            if stage not in BACKEND_STAGES:
                raise
            failures.append(label)
            print(f"FAILED: {label}: {error}", file=sys.stderr, flush=True)
        finally:
            print(f"<== {label}: {time.monotonic() - started:.3f}s", flush=True)
    if stage in ("All", "Contracts"):
        config = json.loads(run("Compose structure", ["docker", "compose", "--env-file", ".env.example", "config", "--format", "json"], capture=True))
        for name, consumer in (("document-processor", "material-worker"), ("api-init", "chat-worker")):
            if name not in config["services"] or config["services"][name].get("profiles") or not config["services"][consumer]["depends_on"].get(name):
                raise RuntimeError(f"Required execution image is not enabled: {name}")
        if {"runtime", "platform-reconciler", "workspace-general"} & config["services"].keys():
            raise RuntimeError("Retired execution service in Workspace deployment")
    if failures:
        raise RuntimeError("Workspace checks failed: " + ", ".join(failures))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-frontend-tests", action="store_true")
    parser.add_argument("--stage", choices=STAGES, default="All")
    parser.add_argument("--api-part", choices=("regular", "migrations"))
    args = parser.parse_args()
    main(args.skip_frontend_tests, args.stage, args.api_part)
