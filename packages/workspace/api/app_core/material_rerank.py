"""Optional single-pass ranking for a bound Workspace material tool call."""

from dataclasses import dataclass

from django.conf import settings
import redis

from .material_contract import KnowledgeError, sha256_bytes
from .material_evidence import _bounded_utf8_prefix
from .material_identity import canonical_json, representation_id, require_representation_input
from .models import DerivedRepresentation, MaterialResultSnapshot
from .model_adapter.common import ModelProviderError, resolve_model_secret
from .model_adapter.material_relevance import score_passages
from .runtime_client import has_execution_lease
from .workspace_resources import models_for_workspace


POOL = 50
PAGE = 8
SNIPPET_BYTES = 900


def _model(run):
    return models_for_workspace(run.workspace_id).select_related("provider").filter(
        pk=run.modelConfig_id, provider_id=settings.MATERIAL_RERANK_PROVIDER_ID,
        provider__enabled=True, provider__archivedAt__isnull=True,
        provider__apiBase=settings.MATERIAL_RERANK_API_BASE,
        resolvedApiBase=settings.MATERIAL_RERANK_API_BASE,
    ).first()


def enabled(run):
    return bool(settings.MATERIAL_RERANK_PROVIDER_ID and _model(run) is not None)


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


def order_window(window, query, resume, refresh):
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
        def check():
            access, current, call_pk = refresh()
            run = access.agent_run
            model = _model(run)
            if (model is None or run.status != "running" or not has_execution_lease(run, access.authorization_digest)
                    or _fingerprint(current[:POOL]) != digest):
                raise KnowledgeError("material_search_refresh_required")
            return model, call_pk

        def authorize():
            model, call_pk = check()
            reserve_dispatch(call_pk)
            try:
                secret = resolve_model_secret(model)
            except ModelProviderError:
                return None
            # Provider configuration or a source grant may change during lookup.
            check()
            return secret

        if len(pool) > 1:
            scores = score_passages(
                api_base=settings.MATERIAL_RERANK_API_BASE, model=settings.MATERIAL_RERANK_MODEL,
                query=query, passages=[_bounded_utf8_prefix(row.boundedText, SNIPPET_BYTES) for row in pool],
                authorize=authorize,
            )
            check()
            if scores is not None:
                indices.sort(key=scores.__getitem__, reverse=True)
        order = Ordering(indices, digest)
    return [pool[i] for i in order.indices[order.offset:]], order
