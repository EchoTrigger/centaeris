"""Select product builds from the monorepo; no deployment or publication."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def source_revision(clean=True):
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise RuntimeError("Source revision must be one complete checkout SHA")
    if clean and subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=no"], cwd=ROOT, text=True).strip():
        raise RuntimeError("Artifact builds require clean tracked source")
    return revision


def build_commands(product, release=False):
    pnpm = "pnpm.cmd" if os.name == "nt" else "pnpm"
    if product == "installer":
        return [["cargo", "build", "--locked", "--manifest-path", "packages/workspace/installer/Cargo.toml",
                 *(["--release"] if release else [])]]
    if product == "agent-worker":
        return [[pnpm, "--filter", "@centaeris/agent-worker", "install", "--frozen-lockfile"],
                [pnpm, "--filter", "@centaeris/agent-worker", "run", "build"]]
    if product == "web":
        return [[pnpm, "--filter", "web...", "--filter", "centaeris", "install", "--frozen-lockfile"],
                [pnpm, "--filter", "web", "run", "build"]]
    python = {"api": "api", "document-processor": "centaeris-document-processor"}
    if product in python:
        return [["uv", "sync", "--frozen", "--package", python[product]]]
    if product == "workspace-images":
        return [[sys.executable, "scripts/workspace/build.py"]]
    raise ValueError(f"Unknown product: {product}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("build",))
    parser.add_argument("product", choices=("web", "api", "agent-worker", "document-processor",
                                           "installer", "workspace-images"))
    parser.add_argument("--release", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    commands = build_commands(args.product, args.release)
    if args.dry_run:
        print(json.dumps(commands))
        return
    for command in commands:
        subprocess.run(command, cwd=ROOT, check=True,
                       env={**os.environ, "CARGO_BUILD_JOBS": os.environ.get("CARGO_BUILD_JOBS", "2")})


if __name__ == "__main__":
    main()
