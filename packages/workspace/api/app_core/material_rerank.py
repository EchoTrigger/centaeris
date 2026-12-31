"""Optional single-pass ranking for a bound Workspace material tool call."""

from dataclasses import dataclass
from http.client import HTTPException
import time

from django.conf import settings
from django.db.models import Q
import redis

from .credentials import CredentialDecryptionError, decrypt_credential_secret
from .decision_models import decision_routes, dispatch_authority, linked_credentials
from .delegated_execution import current_execution_lease
from .material_context import indexed_text
from .material_contract import KnowledgeError, sha256_bytes
from .material_identity import canonical_json, representation_id, require_representation_input
from .model_access import run_model_allowed
from .model_adapter.common import release_model_connection
from .model_adapter.material_relevance import DispatchGrant, score_passages
from .models import DerivedRepresentation, MaterialResultSnapshot, ProviderCredential, WorkspaceMaterialRanking
from .model_catalog import request_model_catalog
from .workspace_run_lease import guard_workspace_run


POOL = 50
PAGE = 8


def enabled(run):
    return WorkspaceMaterialRanking.objects.filter(
        workspace_id=run.workspace_id, enabled=True,
    ).exists() and run_model_allowed(run)


def _route(binding):
    try:
        catalog = request_model_catalog()
    except (RuntimeError, OSError, HTTPException, UnicodeError):
        return None
    return next((route for route in decision_routes(catalog)
                 if route.provider_id == binding.providerId and route.model == binding.model), None)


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
    if not claimed or MaterialResultSnapshot.objects.filter(Q(call_id=call_pk) | Q(child_call_id=call_pk)).exists():
        raise KnowledgeError("material_search_dispatch_conflict")


def _fingerprint(pool):
    rows = []
    for item in pool:
        if sha256_bytes(item.boundedText.encode()) != item.textSha256:
            raise KnowledgeError("material_search_refresh_required")
        rows.append([item.pk, item.representation_id, item.textSha256, item.contextSpans,
                     item.canonicalSpanText, item.locator, item._score,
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
    active = WorkspaceMaterialRanking.objects.filter(workspace_id=workspace_id, enabled=True)
    binding = active.defer("encryptedSecret").first()
    if binding is None:
        raise KnowledgeError("material_search_refresh_required")
    selected = active.filter(
        pk=binding.pk, revision=binding.revision, providerId=binding.providerId, model=binding.model,
        credentialProvider_id=binding.credentialProvider_id, endpoint=binding.endpoint,
    )
    credentials = identity = None
    execution = None

    def check():
        nonlocal execution
        access, current, call_pk = refresh()
        run, child = access.agent_run, access.child
        if access.workspace_lease is not None:
            with guard_workspace_run(access.workspace_lease) as current_run:
                if child or current_run.pk != run.pk or current_run.authorization.digest != access.authorization_digest:
                    raise KnowledgeError("material_search_refresh_required")
                lease_owner = str(access.workspace_lease.token)
        elif settings.WORKSPACE_EXECUTOR == "worker":
            raise KnowledgeError("material_search_refresh_required")
        else:
            lease_owner = current_execution_lease(
                run, access.authorization_digest, child.job_id if child else None, child.lease_owner if child else None,
            )
        # A replacement worker cannot inherit the original batch or its reservation.
        observed = (call_pk, run.pk, run.membership_ref, access.authorization_digest, lease_owner, child)
        if (not lease_owner or run.workspace_id != workspace_id or (not child and run.status != "running")
                or (execution is not None and observed != execution)
                or _fingerprint(current[:POOL]) != digest
                or not run_model_allowed(run)
                or not selected.exists()
                or (credentials is not None and not credentials.exists())):
            raise KnowledgeError("material_search_refresh_required")
        execution = observed
        return call_pk, access, lease_owner

    release_model_connection()
    route = _route(binding)
    if route is None or route.endpoint != binding.endpoint:
        check()
        return None
    if binding.credentialProvider_id:
        available = linked_credentials(workspace_id, route).filter(provider_id=binding.credentialProvider_id)
        identity = available.only("pk", "version").first()
        if not identity:
            check()
            return None
        credentials = available.filter(pk=identity.pk, version=identity.version)

    reserved = False

    def authorize():
        nonlocal reserved
        call_pk, _, _ = check()
        if not reserved:
            reserve_dispatch(call_pk)
            reserved = True
            check()
        try:
            source = credentials if credentials is not None else selected
            secret = decrypt_credential_secret(source.values_list("encryptedSecret", flat=True).get())
        except (ProviderCredential.DoesNotExist, WorkspaceMaterialRanking.DoesNotExist):
            raise KnowledgeError("material_search_refresh_required") from None
        except CredentialDecryptionError:
            return None
        call_pk, access, lease_owner = check()
        return DispatchGrant(secret, dispatch_authority(
            workspace_id=workspace_id, membership_id=access.agent_run.membership_ref, access=access,
            lease_owner=lease_owner, call_ref=call_pk, revision=binding.revision, route=route, credential=identity,
        ), via_worker=access.workspace_lease is not None)

    scores = score_passages(
        endpoint=route.endpoint, model=binding.model, started_at=started_at,
        query=query, passages=[indexed_text(row) for row in pool],
        authorize=authorize,
    )
    check()
    return scores
