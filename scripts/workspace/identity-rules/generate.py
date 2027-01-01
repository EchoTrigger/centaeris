"""Generate the identity rule contracts from Django Ninja's public OpenAPI.

pnpm --filter @centaeris/identity-rules install --frozen-lockfile
uv run --frozen --package api python scripts/workspace/identity-rules/generate.py [--check]
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
ROUTES = ROOT / "packages/workspace/web/src/routes"
TARGET = ROUTES / "IdentityGroups.generated.ts"
PREFIX = "/api/workspaces/{workspace_id}/identity-groups"


def identity_spec():
    sys.path.insert(0, str(ROOT / "packages/workspace/api"))
    os.environ["DJANGO_SETTINGS_MODULE"] = "api.test_settings"
    import django

    django.setup()
    from api.ninja_api import api

    document = api.get_openapi_schema()
    paths = {path: item for path, item in document["paths"].items()
             if path == PREFIX or path.startswith(PREFIX + "/")}
    if not paths:
        raise ValueError("Missing identity rule routes")

    # Keep Ninja's schemas intact, including the references within unions.
    schemas = {}

    def collect(value):
        if isinstance(value, dict):
            if "$ref" in value:
                key = value["$ref"].removeprefix("#/components/schemas/")
                if key not in schemas:
                    schemas[key] = document["components"]["schemas"][key]
                    collect(schemas[key])
            for child in value.values():
                collect(child)
        elif isinstance(value, list):
            for child in value:
                collect(child)

    collect(paths)
    return {
        "openapi": document["openapi"], "info": document["info"], "paths": paths,
        "components": {"schemas": schemas, "securitySchemes": document["components"].get("securitySchemes", {})},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Fail if the checked-in contract differs")
    parser.add_argument("--export", action="store_true", help="Print the scoped OpenAPI document and stop")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        os.environ.update(TEMP=tmp, TMP=tmp, TMPDIR=tmp)
        tempfile.tempdir = tmp
        spec = json.dumps(identity_spec(), sort_keys=True)
        if args.export:
            print(spec)
            return
        source = Path(tmp) / "openapi.json"
        output = Path(tmp) / TARGET.name
        source.write_text(spec, encoding="utf-8")
        pnpm = "pnpm.cmd" if os.name == "nt" else "pnpm"
        subprocess.run([pnpm, "exec", "orval", "--config", "orval.config.cjs"], cwd=HERE, check=True,
                       env={**os.environ, "IDENTITY_OPENAPI": str(source), "IDENTITY_ZOD": str(output)})
        generated = output.read_text(encoding="utf-8").rstrip() + "\n"
        if args.check:
            if list(ROUTES.glob("IdentityGroup*.generated.ts")) != [TARGET] or TARGET.read_text(encoding="utf-8") != generated:
                raise SystemExit(f"Stale identity rule contract. Run {Path(__file__).relative_to(ROOT)} again without --check.")
        else:
            TARGET.write_text(generated, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
