"""Deployment-owned decision model bindings, keyed by workspace ID."""
from dataclasses import dataclass, field
import json


@dataclass(frozen=True)
class DecisionBinding:
    provider_id: str
    model: str
    credential_provider_id: str | None = None
    api_key: str | None = field(default=None, repr=False)


def _unique_fields(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError
    return values


def material_rerank_config(raw: str, *, bm25: bool) -> dict[str, DecisionBinding]:
    try:
        entries = json.loads(raw or "{}", object_pairs_hook=_unique_fields)
        if not isinstance(entries, dict) or (entries and not bm25):
            raise ValueError
        bindings = {}
        for workspace, route in entries.items():
            if not workspace.strip() or not isinstance(route, dict) or set(route) not in (
                {"providerId", "model", "apiKey"}, {"providerId", "model", "credentialProviderId"},
            ):
                raise ValueError
            if not all(isinstance(v, str) and v.strip() and v == v.strip() for v in route.values()):
                raise ValueError
            bindings[workspace] = DecisionBinding(
                route["providerId"], route["model"], route.get("credentialProviderId"), route.get("apiKey"),
            )
        return bindings
    except ValueError:
        raise RuntimeError("Invalid MATERIAL_RERANK_CONFIG or BM25 is disabled") from None
