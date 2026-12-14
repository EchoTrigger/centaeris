"""Optional single-pass ranking for a bound Workspace material tool call."""

from dataclasses import dataclass
from http.client import HTTPException
import time

from django.conf import settings
import redis

from .credentials import CredentialDecryptionError, decrypt_credential_secret
from .material_contract import KnowledgeError, sha256_bytes
from .material_evidence import _bounded_utf8_prefix
from .material_identity import canonical_json, representation_id, require_representation_input
from .model_adapter.common import release_model_connection
from .model_adapter.material_relevance import score_passages
from .models import DerivedRepresentation, MaterialResultSnapshot, ProviderCredential
from .runtime_client import has_execution_lease, request_model_catalog


POOL = 50
PAGE = 8
SNIPPET_BYTES = 900


def enabled(run):
    return run.workspace_id in settings.MATERIAL_RERANK_CONFIG


@dataclass(frozen=True)
class DecisionRoute:
    endpoint: str
    template_id: str | None = None
    api_base: str | None = None


def _route(binding):
    try:
        catalog = request_model_catalog(timeout=1.0)
    except (RuntimeError, OSError, HTTPException, UnicodeError):
        return None
    routes = catalog.get("decisionModels")
    if not isinstance(routes, list):
        return None
    route = next((row for row in routes if isinstance(row, dict)
                  and row.get("providerId") == binding.provider_id and row.get("model") == binding.model), None)
    if not route or route.get("api") != "systemone" or not isinstance(route.get("endpoint"), str):
        return None
    if binding.api_key is not None:
        return DecisionRoute(route["endpoint"])
    provider = next((row for row in catalog["providers"] if isinstance(row, dict)
                     and row.get("providerId") == binding.provider_id), None)
    if not provider or not provider.get("catalogId") or not provider.get("apiBase"):
        return None
    return DecisionRoute(route["endpoint"], provider["catalogId"], provider["apiBase"])


def verify_inputs(candidates, attachments, spec_digest):
    ids = {row.representation_id for row in candidates}
    items = DerivedRepresentation.objects.only(
        "representationId", "processingSpecification", "ownerKind", "ownerId", "ownerContentGeneration",
        "ownerSha256").filter(processingSpecification_id=spec_digest).in_bulk(ids)
    if items.keys() != ids:
        raise KnowledgeError("material_search_refresh_required")
    for key, item in items.items():
        identity = {"ownerKind": item.ownerKind, "ownerId": item.ownerId,
                    "generation": item.ownerContentGeneration, "sha256": item.ownerSha256}
        if representation_id(identity, spec_digest) != key:
            raise KnowledgeError("material_search_refresh_required")
        if key in attachments:
            require_representation_input(item, attachments[key])


def reserve_dispatch(call_pk):
    # Fence overlapping retries across API workers without holding a transaction
    # through the provider wait. Completed calls replay their durable snapshot.
    key = "materials:rerank:" + sha256_bytes(call_pk.encode())
    try:
        with redis.Redis.from_url(settings.REDIS_URL, socket_timeout=1, socket_connect_timeout=1) as client:
            claimed = client.set(key, "1", nx=True, ex=60)
    except redis.RedisError:
        raise KnowledgeError("material_search_dispatch_unavailable", 503) from None
    if not claimed or MaterialResultSnapshot.objects.filter(call_id=call_pk).exists():
        raise KnowledgeError("material_search_dispatch_conflict")


def _fingerprint(pool):
    rows = []
    for item in pool:
        if sha256_bytes(item.boundedText.encode()) != item.textSha256:
            raise KnowledgeError("material_search_refresh_required")
        rows.append([item.pk, item.representation_id, item.textSha256, item.canonicalSpanText, item.locator, item._score,
                     item._source_updated_at.isoformat()])
    return sha256_bytes(canonical_json(rows))


@dataclass(frozen=True)
class Ordering:
    indices: list[int]
    digest: str
    offset: int = 0

    def advance(self, count):
        return {"indices": self.indices, "digest": self.digest, "offset": self.offset + count}


def order_window(window, query, resume, refresh, workspace_id):
    """Keep the BM25 tail separate. Only a fresh first page may dispatch."""
    pool = window[:POOL]
    digest = _fingerprint(pool)
    indices = list(range(len(pool)))
    if resume is not None:
        if (resume["digest"] != digest or sorted(resume["indices"]) != indices
                or not 0 < resume["offset"] < len(pool)):
            raise KnowledgeError("material_search_refresh_required")
        order = Ordering(**resume)
    else:
        if len(pool) > 1:
            scores = _score(pool, query, refresh, digest, workspace_id)
            if scores is not None:
                indices.sort(key=scores.__getitem__, reverse=True)
        order = Ordering(indices, digest)
    return [pool[i] for i in order.indices[order.offset:]], order


def _score(pool, query, refresh, digest, workspace_id):
    started_at = time.monotonic()
    binding = settings.MATERIAL_RERANK_CONFIG[workspace_id]
    credentials = None

    def check():
        access, current, call_pk = refresh()
        run = access.agent_run
        if (run.workspace_id != workspace_id or run.status != "running"
                or not has_execution_lease(run, access.authorization_digest)
                or _fingerprint(current[:POOL]) != digest
                or (credentials is not None and not credentials.exists())):
            raise KnowledgeError("material_search_refresh_required")
        return call_pk

    release_model_connection()
    route = _route(binding)
    if route is None:
        check()
        return None
    if binding.credential_provider_id:
        available = ProviderCredential.objects.filter(
            provider_id=binding.credential_provider_id, provider__workspace_id=workspace_id,
            provider__enabled=True, provider__archivedAt__isnull=True,
            provider__template_id=route.template_id, provider__apiBase=route.api_base,
        )
        identity = available.values("pk", "version").first()
        if not identity:
            check()
            return None
        credentials = available.filter(**identity)

    def authorize():
        reserve_dispatch(check())
        secret = binding.api_key
        if credentials is not None:
            try:
                secret = decrypt_credential_secret(credentials.get().encryptedSecret)
            except ProviderCredential.DoesNotExist:
                raise KnowledgeError("material_search_refresh_required") from None
            except CredentialDecryptionError:
                return None
        check()
        return secret

    scores = score_passages(
        endpoint=route.endpoint, model=binding.model, started_at=started_at,
        query=query, passages=[_bounded_utf8_prefix(row.boundedText, SNIPPET_BYTES) for row in pool],
        authorize=authorize,
    )
    check()
    return scores
