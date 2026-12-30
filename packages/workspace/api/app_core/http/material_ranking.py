"""Workspace administrator controls for optional material reranking."""

from http.client import HTTPException

from django.conf import settings
from django.db import transaction
from ninja import Router, Status
from pydantic import Field

from app_core.credentials import (
    CredentialDecryptionError, decrypt_credential_secret, encrypt_credential_secret, validate_bearer_token,
)
from app_core.decision_models import decision_routes, dispatch_authority, linked_credentials
from app_core.material_contract import KnowledgeError
from app_core.model_adapter.material_relevance import DispatchGrant, probe_inputs, score_passages
from app_core.models import WorkspaceMaterialRanking
from app_core.model_catalog import request_model_catalog
from app_core.workspace_access import (
    WORKSPACE_ADMIN_ROLES, locked_workspace_membership_for, workspace_membership_for,
)
from .response_schema import COMMON_ERROR_RESPONSES
from .schema import OkResponse, StrictSchema
from .security import session_auth

router = Router(tags=["material-ranking"], by_alias=True, auth=session_auth)


class DecisionModel(StrictSchema):
    provider_id: str
    provider_name: str
    model: str
    display_name: str
    credential_provider_id: str | None


class DecisionModels(StrictSchema):
    models: list[DecisionModel]


class Ranking(StrictSchema):
    enabled: bool
    revision: int
    provider_id: str | None
    model: str | None
    display_name: str | None
    credential_provider_id: str | None
    has_api_key: bool


class RankingEnvelope(StrictSchema):
    bm25_enabled: bool
    ranking: Ranking


class RankingInput(StrictSchema):
    revision: int = Field(ge=0)
    enabled: bool
    provider_id: str | None = None
    model: str | None = None
    credential_provider_id: str | None = None
    api_key: str | None = Field(default=None, repr=False, json_schema_extra={"writeOnly": True})


def _routes():
    try:
        return decision_routes(request_model_catalog())
    except (RuntimeError, OSError, HTTPException, UnicodeError):
        return []


def _match(routes, provider_id, model):
    return next((route for route in routes if route.provider_id == provider_id and route.model == model), None)


def _serialize(row, route=None):
    return {"bm25Enabled": settings.MATERIAL_BM25_ENABLED, "ranking": {
        "enabled": bool(row and row.enabled),
        "revision": row.revision if row else 0,
        "providerId": row.providerId or None if row else None,
        "model": row.model or None if row else None,
        "displayName": route.display_name if route else None,
        "credentialProviderId": row.credentialProvider_id if row else None,
        "hasApiKey": bool(row and row.encryptedSecret and (route is None or row.endpoint == route.endpoint)),
    }}


def _admin(request, workspace_id):
    return workspace_membership_for(request.user, workspace_id, allowed_roles=WORKSPACE_ADMIN_ROLES) is not None


@router.get("/workspaces/{workspace_id}/decision-models",
            response={200: DecisionModels} | COMMON_ERROR_RESPONSES)
def list_decision_models(request, workspace_id: str):
    if not _admin(request, workspace_id):
        return Status(404, {"error": "workspace_not_found"})
    routes = _routes()
    if not routes:
        return Status(503, {"error": "decision_catalog_unavailable"})
    return {"models": [{
        "providerId": route.provider_id, "providerName": route.provider_name,
        "model": route.model, "displayName": route.display_name,
        "credentialProviderId": linked_credentials(workspace_id, route).values_list("provider_id", flat=True).first(),
    } for route in routes]}


@router.get("/workspaces/{workspace_id}/material-ranking",
            response={200: RankingEnvelope} | COMMON_ERROR_RESPONSES)
def read_material_ranking(request, workspace_id: str):
    if not _admin(request, workspace_id):
        return Status(404, {"error": "workspace_not_found"})
    row = WorkspaceMaterialRanking.objects.filter(workspace_id=workspace_id).first()
    route = _match(_routes(), row.providerId, row.model) if row and row.providerId else None
    return _serialize(row, route)


class RankingError(Exception):
    def __init__(self, status, code):
        self.response = Status(status, {"error": code})


def _resolve(request, workspace_id, payload):
    if not _admin(request, workspace_id):
        raise RankingError(404, "workspace_not_found")
    if not payload.enabled:
        if any(v is not None for v in (payload.provider_id, payload.model, payload.credential_provider_id, payload.api_key)):
            raise RankingError(400, "material_ranking_invalid")
        return None
    if not settings.MATERIAL_BM25_ENABLED:
        raise RankingError(409, "material_bm25_disabled")
    routes = _routes()
    if not routes:
        raise RankingError(503, "decision_catalog_unavailable")
    route = _match(routes, payload.provider_id, payload.model)
    if route is None:
        raise RankingError(400, "decision_model_invalid")
    return route


def _locked_config(request, workspace_id, payload, route):
    member = locked_workspace_membership_for(request.user, workspace_id, allowed_roles=WORKSPACE_ADMIN_ROLES)
    if member is None:
        raise RankingError(404, "workspace_not_found")
    row = WorkspaceMaterialRanking.objects.select_for_update().filter(workspace_id=workspace_id).first()
    if payload.revision != (row.revision if row else 0):
        raise RankingError(409, "material_ranking_changed")
    if route is None:
        return row, None, member, None
    if payload.credential_provider_id is not None:
        credential = linked_credentials(workspace_id, route).select_for_update().filter(
            provider_id=payload.credential_provider_id).first()
        if payload.api_key is not None or credential is None:
            raise RankingError(400, "decision_credential_invalid")
        return row, credential.encryptedSecret, member, credential
    if payload.api_key is not None:
        try:
            key = validate_bearer_token(payload.api_key)
        except ValueError:
            raise RankingError(400, "decision_credential_invalid") from None
        return row, encrypt_credential_secret(key), member, None
    if (not row or not row.encryptedSecret
            or (row.providerId, row.model, row.endpoint) != (route.provider_id, route.model, route.endpoint)):
        raise RankingError(400, "decision_credential_required")
    return row, row.encryptedSecret, member, None


@router.put("/workspaces/{workspace_id}/material-ranking",
            response={200: RankingEnvelope} | COMMON_ERROR_RESPONSES)
def save_material_ranking(request, workspace_id: str, payload: RankingInput):
    try:
        route = _resolve(request, workspace_id, payload)
        with transaction.atomic():
            row, encrypted, _, _ = _locked_config(request, workspace_id, payload, route)
            if not row and not route:
                return _serialize(None)
            if row is None:
                row = WorkspaceMaterialRanking(workspace_id=workspace_id)
            else:
                row.revision += 1
            row.enabled = payload.enabled
            if route:
                row.providerId = route.provider_id
                row.model = route.model
                row.endpoint = route.endpoint
                row.credentialProvider_id = payload.credential_provider_id
                row.encryptedSecret = "" if payload.credential_provider_id else encrypted
            row.save()
            return _serialize(row, route)
    except RankingError as error:
        return error.response


@router.post("/workspaces/{workspace_id}/material-ranking/test",
             response={200: OkResponse} | COMMON_ERROR_RESPONSES)
def test_material_ranking(request, workspace_id: str, payload: RankingInput):
    try:
        route = _resolve(request, workspace_id, payload)
        if not route:
            raise RankingError(400, "material_ranking_invalid")

        def authorize():
            with transaction.atomic():
                row, encrypted, member, credential = _locked_config(request, workspace_id, payload, route)
                if row and row.providerId and (
                    row.providerId, row.model, row.endpoint
                ) != (route.provider_id, route.model, route.endpoint):
                    raise RankingError(400, "decision_model_invalid")
                try:
                    return DispatchGrant(decrypt_credential_secret(encrypted), dispatch_authority(
                        workspace_id=workspace_id, membership_id=member.pk, revision=payload.revision,
                        route=route, credential=credential,
                    ), via_worker=True)
                except CredentialDecryptionError:
                    raise RankingError(400, "decision_credential_invalid") from None

        scores = score_passages(
            endpoint=route.endpoint, model=route.model, authorize=authorize,
            **probe_inputs(),
        )
        return {"ok": scores is not None and len(scores) == 2}
    except KnowledgeError as error:
        return RankingError(error.status, error.code).response
    except RankingError as error:
        return error.response
