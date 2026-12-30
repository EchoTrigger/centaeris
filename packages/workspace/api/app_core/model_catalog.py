"""Read the product catalog without booting the execution runtime."""
from functools import cache
import json
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3] / "model-catalog" / "centaeris_model_catalog"


def _load_catalog(root):
    try:
        catalog = json.loads((root / "catalog.json").read_text(encoding="utf-8"))
        if not isinstance(catalog, dict) or catalog.get("schema") != "centaeris.model_catalog.v1":
            raise ValueError
        if not isinstance(catalog.get("providers"), list):
            raise ValueError
        for provider in catalog["providers"]:
            logo = provider["logoId"]
            if not isinstance(logo, str) or not logo.isalnum():
                raise ValueError
            provider["logoSvg"] = (root / "logos" / f"{logo}.svg").read_text(encoding="utf-8")
    except (OSError, KeyError, TypeError, ValueError) as error:
        raise RuntimeError("workspace_model_catalog_response_invalid") from error
    return catalog


@cache
def request_model_catalog():
    return _load_catalog(_ROOT)