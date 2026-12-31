"""Cross-platform Worker and frontend source gates."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]


def run_command(args, capture=False):
    print("==> " + " ".join(args), flush=True)
    env = {**os.environ, "CARGO_BUILD_JOBS": os.environ.get("CARGO_BUILD_JOBS", "1")}
    if os.name == "nt":
        bash = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Git/bin/bash.exe"
        if not bash.is_file():
            raise RuntimeError(f"Git Bash is required: {bash}")
        env["PATH"] = str(bash.parent) + os.pathsep + env["PATH"]
        env["CENTAERIS_TEST_BASH_PATH"] = str(bash)
        env["COMSPEC"] = str(Path(os.environ["SystemRoot"]) / "System32/cmd.exe")
    result = subprocess.run(args, cwd=ROOT, env=env, check=True, text=True,
                            encoding="utf-8", stdout=subprocess.PIPE if capture else None)
    return result.stdout or ""


def check_worker_dependencies(report):
    projects = json.loads(report)
    if len(projects) != 1 or projects[0].get("name") != "@centaeris/agent-worker":
        raise RuntimeError("Expected exactly one Worker package")
    dependencies = projects[0]["dependencies"]
    if not {"@openai/agents", "@anthropic-ai/sandbox-runtime", "zod"} <= dependencies.keys():
        raise RuntimeError("Worker SDK dependencies missing")
    pending = [dependencies]
    while pending:
        for name, package in pending.pop().items():
            if name in {"@centaeris/sdk", "@centaeris/core", "@centaeris/cli", "@centaeris/runtime"}:
                raise RuntimeError(f"Retired execution dependency: {name}")
            if package.get("dependencies"):
                pending.append(package["dependencies"])


def run_gate(stage, run=run_command, platform=sys.platform):
    if stage not in ("Node", "Worker", "Source"):
        raise ValueError(f"Unknown source gate: {stage}")
    run([sys.executable, "-B", "scripts/test_product_licensing.py"])
    pnpm = "pnpm.cmd" if platform == "win32" else "pnpm"
    run([sys.executable, "-B", "scripts/test_product_version.py"])
    run([sys.executable, "-B", "scripts/test_products.py"])
    if stage in ("Worker", "Source"):
        worker = [pnpm, "--filter", "@centaeris/agent-worker"]
        run([*worker, "install", "--frozen-lockfile"])
        check_worker_dependencies(run([*worker, "list", "--prod", "--depth", "Infinity", "--json"], capture=True))
        run([*worker, "run", "typecheck"])
        run([*worker, "run", "test"])
        run([sys.executable, "-B", "-m", "unittest", "discover", "-s",
             "scripts/harbor", "-p", "test_runner.py"])
    if stage in ("Node", "Source"):
        run([sys.executable, "-B", "scripts/test_system_skills.py"])
        run(["node", "--test", "scripts/system-skills.test.mjs", "scripts/product-licenses.test.mjs"])
        run([pnpm, "install", "--frozen-lockfile"])
        run(["node", "scripts/visualization-contract.mjs", "--check"])
        run([pnpm, "--filter", "@centaeris/ui", "run", "typecheck"])
        run([pnpm, "--filter", "@centaeris/visuals", "run", "typecheck"])
        run([pnpm, "run", "lint:ui"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", nargs="?", choices=("Node", "Worker", "Source"), default="Source")
    args = parser.parse_args()
    run_command([sys.executable, "-B", "scripts/test_ci.py"])
    run_gate(args.stage)
