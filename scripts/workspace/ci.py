"""Portable Workspace CI; TEST_POSTGRES_* must select a disposable test database."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
BACKEND_STAGES = ("Contracts", "RuntimePostgres", "ApiPostgres", "Support")
STAGES = ("All", "Rust", "Web", *BACKEND_STAGES)
sys.path.insert(0, str(ROOT / "scripts"))
try:
    from products import rust_packages
finally:
    sys.path.pop(0)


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
        env.setdefault("ENVIRONMENT_EXECUTION_HELPER", "/opt/centaeris/host/execution_agent")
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
        ("Workspace Harbor adapter regressions", ["uv", "run", "--no-project", "--with", "harbor==0.21.0", "python", "-B",
            "-m", "unittest", "discover", "-s", "scripts/harbor", "-p", "test_workspace*.py"]),
        ("Product version parity", [py, "-B", "scripts/workspace/test_product_version.py"]),
        ("Core source resolution", ["node", "--test", "scripts/workspace/core-source.test.mjs"]),
        ("Monorepo Core source", ["node", "--test", "scripts/workspace/source-revision.test.mjs"]),
        ("Rust toolchain consistency", ["node", "--test", "scripts/workspace/rust-toolchain.test.mjs"]),
        ("Transcript exporter cache isolation", [py, "-B", "scripts/workspace/test_transcript_schema.py"]),
        ("Transcript generated contract", [py, "scripts/workspace/transcript-schema.py", "--check"]),
        ("Outbox gate isolation and discovery guards", [py, "scripts/workspace/test_runtime_outbox_gate.py"]),
        ("Outbox PostgreSQL regressions", [*api, "scripts/workspace/runtime_outbox_gate.py"]),
        ("Authorization gate guards", [py, "scripts/workspace/test_authorization_gate.py"]),
        ("AgentRun authorization parity", [py, "scripts/workspace/agent-run-authorization-gate.py"]),
        ("Retired Workspace routes", [*api, "packages/workspace/api/manage.py", "test",
            "app_core.test_http_modernization.RetiredRouteTests", "--noinput",
            "--settings=api.migration_test_settings"]),
        ("Deployment identity contracts", [*api, "scripts/workspace/deployment-contract.test.py"]),
        ("Python discovery gate regressions", [py, "scripts/workspace/python_test_gate.py", "gate"]),
        ("Retained acceptance fixture guards", [py, "-m", "unittest", "discover", "-s", "scripts/workspace/retained_acceptance", "-p", "test_*.py"]),
        ("Performance harness isolation", [py, "-m", "unittest", "discover", "-s", "perf/tests", "-v"]),
        ("Performance workload metrics", ["node", "--test", "perf/tests/k6-metrics.test.mjs"]),
        ("Presentation delivery scenario", ["node", "--test", "perf/tests/presentation-delivery.test.mjs"]),
        ("Document processor tests", ["uv", "run", "--frozen", "--package", "centaeris-document-processor", "python", "scripts/workspace/python_test_gate.py", "document_processor"]),
        ("Django migration drift", [*api, "packages/workspace/api/manage.py", "makemigrations", "--check", "--dry-run", "--settings=api.migration_test_settings", "--skip-checks"]),
        ("Django PostgreSQL suite", django),
        ("First-party MCP Rust/Python client", [*api, "scripts/workspace/platform-mcp-client-gate.py"]),
        ("Node install", [pnpm, "install", "--frozen-lockfile"]),
        ("Performance artifact validation", ["node", "--test", "scripts/workspace/performance-eval-artifact.test.mjs"]),
        ("Chat worker unit tests", [pnpm, "--filter", "@centaeris/agent-worker", "run", "test"]),
        ("Shared frontend types", [pnpm, "--filter", "@centaeris/ui", "run", "typecheck"]),
        ("Web production validation", [pnpm, "--filter", "web", "run", "build"]),
    ]
    if not skip_frontend_tests:
        # Node runs fixture readers in separate processes. Prepare the shared
        # Rust toolchain and registry before those readers invoke Cargo together.
        gates.append(("Web fixture toolchain", ["rustup", "show", "active-toolchain"]))
        gates.append(("Web fixture source", ["node", "scripts/workspace/core-source.mjs"]))
        gates.append(("Web unit tests", [pnpm, "--filter", "web", "run", "test:unit"]))
        gates.append(("Web component interactions", [pnpm, "--filter", "web", "run", "test:components"]))
    rust_gates = []
    for name in rust_packages(hosted=True):
        rust_gates.extend([(f"Rust check {name}", ["cargo", "check", "--locked", "-p", name]),
                           (f"Rust tests {name}", ["cargo", "test", "--locked", "-p", name])])
    rust_labels = {"Core source resolution", "Monorepo Core source", "Rust toolchain consistency",
                   "Transcript exporter cache isolation", "Transcript generated contract"}
    web_labels = {"Node install", "Chat worker unit tests", "Shared frontend types", "Web production validation", "Web fixture toolchain", "Web fixture source", "Web unit tests", "Web component interactions"}
    backend_labels = {
        "Contracts": {"Portable CI behavior", "Product version parity", "Outbox gate isolation and discovery guards",
                      "Authorization gate guards", "AgentRun authorization parity", "Deployment identity contracts",
                      "Django migration drift", "Retired Workspace routes"},
        "RuntimePostgres": {"Outbox PostgreSQL regressions"},
        "ApiPostgres": {"Django PostgreSQL suite", "First-party MCP Rust/Python client"},
        "Support": {"Workspace Harbor adapter regressions", "Python discovery gate regressions", "Worker tests",
                    "Retained acceptance fixture guards", "Performance harness isolation", "Performance workload metrics",
                    "Presentation delivery scenario",
                    "Document processor tests", "Performance artifact validation"},
    }
    if api_part == "migrations":
        backend_labels["ApiPostgres"].remove("First-party MCP Rust/Python client")
    if stage == "Rust":
        gates = [gate for gate in gates if gate[0] in rust_labels] + rust_gates
    elif stage == "Web":
        gates = [gate for gate in gates if gate[0] in web_labels]
    elif stage in BACKEND_STAGES:
        gates = [gate for gate in gates if gate[0] in backend_labels[stage]]
    else:
        gates = gates[:5] + rust_gates + gates[5:]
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
        for name, consumer in (("document-processor", "material-worker"), ("workspace-general", "runtime")):
            if name not in config["services"] or config["services"][name].get("profiles") or not config["services"][consumer]["depends_on"].get(name):
                raise RuntimeError(f"Required execution image is not enabled: {name}")
    if failures:
        raise RuntimeError("Workspace checks failed: " + ", ".join(failures))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-frontend-tests", action="store_true")
    parser.add_argument("--stage", choices=STAGES, default="All")
    parser.add_argument("--api-part", choices=("regular", "migrations"))
    args = parser.parse_args()
    main(args.skip_frontend_tests, args.stage, args.api_part)
