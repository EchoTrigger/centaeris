"""Resolve native decision routes separately from the chat model catalog."""

from dataclasses import dataclass

from .models import ProviderCredential


@dataclass(frozen=True)
class DecisionRoute:
    provider_id: str
    provider_name: str
    model: str
    display_name: str
    endpoint: str
    template_id: str | None
    api_base: str | None


def decision_routes(catalog):
    definitions = catalog.get("decisionModels")
    if not isinstance(definitions, list):
        return []
    providers = {p["providerId"]: p for p in catalog.get("providers") or []
                 if isinstance(p, dict) and isinstance(p.get("providerId"), str)}
    routes = []
    for item in definitions:
        if not isinstance(item, dict) or item.get("api") != "systemone":
            continue
        if not all(isinstance(item.get(key), str) and item[key] for key in ("providerId", "model", "endpoint")):
            continue
        provider_id = item["providerId"]
        provider = providers.get(provider_id, {})
        name = provider.get("displayName") or ("TypeSafe" if provider_id == "typesafe.default" else provider_id)
        routes.append(DecisionRoute(
            provider_id, name, item["model"], item.get("displayName") or item["model"],
            item["endpoint"], provider.get("catalogId"), provider.get("apiBase"),
        ))
    return routes


def linked_credentials(workspace_id, route):
    if not route.template_id or not route.api_base:
        return ProviderCredential.objects.none()
    return ProviderCredential.objects.filter(
        provider__workspace_id=workspace_id, provider__enabled=True, provider__archivedAt__isnull=True,
        provider__template_id=route.template_id, provider__apiBase=route.api_base,
    )
