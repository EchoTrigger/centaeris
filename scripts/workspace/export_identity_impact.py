"""Export the impact components used by the Workspace HTTP API for Orval."""
import json
import os
from pathlib import Path
import sys

import django


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packages/workspace/api"))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "api.test_settings")
    django.setup()
    from api.ninja_api import api
    from app_core.http.identity_group_schema import HistoricalImpact, RuleImpact
    from pydantic.json_schema import models_json_schema

    # Use Pydantic to select the transitive response components. Keep the actual
    # Ninja OpenAPI schemas, including their public property names.
    _, definitions = models_json_schema([(schema, "serialization") for schema in (RuleImpact, HistoricalImpact)])
    document = api.get_openapi_schema()
    components = document["components"]["schemas"]
    json.dump({
        "openapi": document["openapi"], "info": document["info"], "paths": {},
        "components": {"schemas": {name: components[name] for name in definitions["$defs"]}},
    }, sys.stdout)


if __name__ == "__main__":
    main()
