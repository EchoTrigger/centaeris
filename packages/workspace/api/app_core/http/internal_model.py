from base64 import urlsafe_b64encode
import hashlib
import hmac
import json
from pathlib import Path
import re
import secrets
import threading

from asgiref.sync import sync_to_async
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.db import connection
from ninja import Router

from app_core.api_memory import bind_agent_run
from app_core.credentials import CredentialDecryptionError, decrypt_credential_secret
from app_core.model_adapter import (
    ModelProviderError,
    credential_for_model,
    encode_model_stream_event,
    run_model,
    safe_model_error_reason,
    stream_model_async,
    validate_prepared_prompt,
)
from app_core.models import (
    AgentRunAuthorization,
    ModelConfig,
    ModelEndpointValidationError,
    validate_model_endpoint,
)
from app_core.model_adapter.common import PREPARED_PROMPT_FIELDS
from app_core.model_adapter.common import model_database_call, model_database_operation
from app_core.session_payload import decode_session_payload
from app_core.runtime_contract import (
    MODEL_RUN_SCHEMA,
    agent_run_binding_matches,
    _validated_authorization_digest,
    _verify_authorization_digest_signature,
    require_sha256,
    require_opaque_ref,
    validate_agent_run_authorization_payload,
)
from app_core.runtime_client import _validate_agent_run_binding, agent_run_lifecycle_job_id
from app_core.shared_source_scope import (
    render_shared_material_message, shared_material_context,
    shared_material_context_digest, shared_source_ids_for_run,
)
from app_core.workspace_access import agent_run_membership_is_current

from .security import internal_token_auth
from .stream_response import OwnedAsyncStreamingHttpResponse


router = Router(tags=["internal"], by_alias=True)
MODEL_RUN_MAX_BODY_BYTES = 128 * 1024 * 1024
SHARED_MATERIAL_CONTEXT_AUTHORITY_DENIED = "shared_material_context_authority_denied"
NATIVE_MODEL_GRANT_FIELDS = (
    "agentRunId", "authorizationRef", "authorizationDigest", "leaseOwner", "providerId",
)
_SQL_ROOT = Path(__file__).resolve().parents[1]
_MODEL_EXECUTION_AUTHORITY = (_SQL_ROOT / "model_execution_authority.sql").read_text(encoding="utf-8")
NATIVE_MODEL_AUTHORITY_SQL = re.sub(
    r"\$[1-7]", "%s",
    (_SQL_ROOT / "native_model_authority.sql").read_text(encoding="utf-8").replace(
        "/* model_execution_authority */", _MODEL_EXECUTION_AUTHORITY,
    ),
)
_MODEL_EXECUTION_SQL = f"""
    WITH requested AS (
        SELECT %s::text AS authorization_digest, %s::text AS child_job_id, %s::text AS child_lease_owner
    )
    SELECT job.lease_owner FROM requested
    JOIN public.app_core_agentrun run ON run.id = %s
    JOIN public.app_core_session session ON session.id = run.session_id
      AND session.current_environment_id = run.environment_id AND session."deletedAt" IS NULL
    JOIN LATERAL ({_MODEL_EXECUTION_AUTHORITY}) job ON TRUE
"""


def _valid_execution_lease_owner(owner):
    return (isinstance(owner, str) and 16 <= len(owner.encode("utf-8")) <= 160
            and not any(ord(char) < 32 or 127 <= ord(char) < 160 for char in owner))


def _current_model_lease(run, digest, job_id=None, child_lease_owner=None):
    with connection.cursor() as cursor:
        cursor.execute(_MODEL_EXECUTION_SQL, [digest, job_id, child_lease_owner, run.pk])
        row = cursor.fetchone()
    return row[0] if row else None


@router.post(
    "/model-runs/shared-material-context/validate",
    auth=internal_token_auth,
    response=None,
    include_in_schema=False,
)
def validate_shared_material_context(request):
    fields = {"schema", "agentRunId", "authorizationRef", "authorizationDigest", "leaseOwner", "contextDigest"}
    try:
        raw = request.read(4097)
        if len(raw) > 4096:
            raise ValueError("shared_material_context_request_too_large")
        body = json.loads(raw)
        if (not isinstance(body, dict) or set(body) != fields
                or body["schema"] != "runtime.shared_material_context.validate.v1"):
            raise ValueError("shared_material_context_request_invalid")
        agent_run_lifecycle_job_id(body["agentRunId"])
        require_opaque_ref("authorizationRef", body["authorizationRef"])
        require_sha256("authorizationDigest", body["authorizationDigest"])
        require_sha256("contextDigest", body["contextDigest"])
        if not _valid_execution_lease_owner(body["leaseOwner"]):
            raise ValueError("shared_material_context_lease_owner_invalid")
    except ValueError:
        return JsonResponse({"error": "shared_material_context_request_invalid"}, status=400)

    if not _shared_material_context_is_authorized(
        body["agentRunId"], body["authorizationRef"], body["authorizationDigest"],
        body["leaseOwner"], body["contextDigest"],
    ):
        return JsonResponse({"error": SHARED_MATERIAL_CONTEXT_AUTHORITY_DENIED}, status=409)
    return HttpResponse(status=204, headers={"Cache-Control": "no-store"})


def _shared_material_context_is_authorized(
    agent_run_id, authorization_ref, authorization_digest, lease_owner, context_digest, *, messages=None,
):
    authorization = AgentRunAuthorization.objects.select_related(
        "agent_run__session", "agent_run__environment",
    ).filter(id=authorization_ref, agent_run_id=agent_run_id,
             digest=authorization_digest).first()
    if authorization is None:
        return False
    run = authorization.agent_run
    environment = run.environment
    if (run.session.purpose != "interactive" or run.app_delegation_id
            or run.status not in {"queued", "running"} or run.preAdmissionCancelledAt is not None
            or run.session.deletedAt is not None or run.session.current_environment_id != environment.pk
            or environment.controller_run_id != run.pk or environment.controller_purpose != "execute"
            or environment.controller_released or environment.controller_lease_owner != lease_owner
            or authorization.payload.get("id") != authorization.pk):
        return False
    try:
        _validate_agent_run_binding(run)
        _verify_authorization_digest_signature(
            authorization.digest, settings.AGENT_RUN_AUTHORIZATION_SIGNING_KEY,
            authorization.signature, schema=authorization.payload["schema"],
        )
    except (RuntimeError, ValueError):
        return False
    context = shared_material_context(run)
    if context is None or shared_material_context_digest(context) != context_digest:
        return False
    if messages is not None:
        expected = {
            "messageId": _stable_session_event_id("workspace-material-message", [run.session_id, run.pk]),
            "role": "user",
            "content": render_shared_material_message(context),
        }
        if expected not in messages:
            return False
    return _current_model_lease(run, authorization.digest) == lease_owner


def _stable_session_event_id(kind, components):
    preimage = json.dumps([kind, components], ensure_ascii=False, separators=(",", ":")).encode()
    return f"evt_v1_{kind}:sha256:{hashlib.sha256(preimage).hexdigest()}"


def _dispatch_message_digest(messages):
    encoded = json.dumps(messages, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()
    return "sha256:" + hashlib.sha256(b"workspace.model_dispatch_messages.v1\0" + encoded).hexdigest()


def _observation_record_digest(sequence, wire, observations):
    fields = [
        wire.get("sessionId"), wire.get("agentRunId"), wire.get("eventId"), wire["payload"].get("purpose"),
        sequence, observations["baseSequence"], observations["previousSequence"],
        observations["observationCount"], observations["changes"], observations["dispatchMessageDigest"],
    ]
    encoded = json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()
    return "sha256:" + hashlib.sha256(b"centaeris.model_observation_record.v1\0" + encoded).hexdigest()


def _model_dispatch(body, binding, lease_owner):
    @model_database_operation
    def authorize():
        if binding:
            if not _shared_material_context_is_authorized(
                body["agentRunId"], body["authorizationRef"], body["authorizationDigest"],
                binding["leaseOwner"], binding["contextDigest"],
                messages=body["preparedPrompt"]["messages"],
            ):
                raise ModelProviderError(SHARED_MATERIAL_CONTEXT_AUTHORITY_DENIED)
            return
        authorization = AgentRunAuthorization.objects.select_related(
            "agent_run__session", "agent_run__environment",
        ).filter(id=body["authorizationRef"], agent_run_id=body["agentRunId"],
                 digest=body["authorizationDigest"]).first()
        if authorization is None:
            raise ModelProviderError("model_dispatch_authority_denied")
        run = authorization.agent_run
        try:
            _validate_agent_run_binding(run)
        except (RuntimeError, ValueError) as error:
            raise ModelProviderError("model_dispatch_authority_denied") from error
        if not _current_model_lease(run, authorization.digest, body.get("subagentJobId"), lease_owner):
            raise ModelProviderError("model_dispatch_authority_denied")
    return authorize


def _valid_shared_material_binding(run, body, messages):
    request_id = body.get("requestId")
    selected_sources = shared_source_ids_for_run(run)
    material_id = _stable_session_event_id("workspace-material-message", [run.session_id, run.pk])
    expected = [message for message in messages if isinstance(message, dict)
                and message.get("messageId") == material_id]
    if "subagentJobId" in body:
        return not expected and "requestId" not in body and "sharedMaterialContext" not in body
    if "requestId" not in body:
        return not selected_sources and not expected and "sharedMaterialContext" not in body
    if not isinstance(request_id, str) or not 1 <= len(request_id) <= 160:
        return False
    event_id = _stable_session_event_id("model_request_started", [request_id])
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT event.sequence, event.payload::text FROM public.app_core_sessionevent event "
            "WHERE event.\"eventId\"=%s AND event.session_id=%s AND event.agent_run_id=%s "
            "AND event.payload->>'type'='model_request_started'",
            [event_id, run.session_id, run.pk],
        )
        record = cursor.fetchone()
    if record is None:
        return False
    sequence, event_json = record
    try:
        wire = decode_session_payload(json.loads(event_json))
        fact = wire["payload"]
    except (KeyError, TypeError, ValueError):
        return False
    if (not isinstance(fact, dict) or fact.get("requestId") != request_id
            or type(wire.get("sequence")) is not int or wire["sequence"] != sequence
            or wire.get("sessionId") != run.session_id or wire.get("agentRunId") != run.pk
            or wire.get("eventId") != event_id):
        return False
    observations = fact.get("observations")
    if (not isinstance(observations, dict)
            or set(observations) != {
                "baseSequence", "previousSequence", "observationCount", "changes",
                "observationDigest", "dispatchMessageDigest",
            }
            or type(observations["baseSequence"]) is not int
            or not 0 < observations["baseSequence"] <= sequence
            or type(observations["observationCount"]) is not int
            or observations["observationCount"] < 0
            or not isinstance(observations["changes"], str)
            or observations["dispatchMessageDigest"] != _dispatch_message_digest(messages)
            or observations["observationDigest"] != _observation_record_digest(sequence, wire, observations)):
        return False
    base, previous = observations["baseSequence"], observations["previousSequence"]
    if base == sequence:
        if previous is not None:
            return False
    elif type(previous) is not int or not base <= previous < sequence:
        return False
    if fact.get("purpose") == "compaction":
        return base == sequence and not expected and "sharedMaterialContext" not in body
    if fact.get("purpose") != "main":
        return False
    binding = body.get("sharedMaterialContext")
    if not expected:
        return "sharedMaterialContext" not in body
    if (not selected_sources or len(expected) != 1 or set(expected[0]) != {"messageId", "role", "content"}
            or expected[0]["role"] != "user" or not isinstance(binding, dict)
            or set(binding) != {"leaseOwner", "contextDigest"}):
        return False
    try:
        require_sha256("contextDigest", binding["contextDigest"])
        return _valid_execution_lease_owner(binding["leaseOwner"])
    except ValueError:
        return False


def _native_model_grant_request(raw_body):
    if len(raw_body) > 4096:
        raise ValueError("native_model_grant_request_too_large")
    body = json.loads(raw_body)
    if (not isinstance(body, dict)
            or set(body) != {*NATIVE_MODEL_GRANT_FIELDS, "schema", "proof"}
            or body["schema"] != "runtime.native_model_grant.request.v1"):
        raise ValueError("native_model_grant_request_invalid")
    for field in ("agentRunId", "authorizationRef", "providerId"):
        value = body[field]
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}", value):
            raise ValueError("native_model_grant_identity_invalid")
    require_sha256("authorizationDigest", body["authorizationDigest"])
    if not _valid_execution_lease_owner(body["leaseOwner"]):
        raise ValueError("native_model_grant_lease_owner_invalid")
    proof = body["proof"]
    if not isinstance(proof, str) or not re.fullmatch(r"hmac-sha256:[0-9a-f]{64}", proof):
        raise ValueError("native_model_grant_proof_invalid")
    return tuple(body[field] for field in NATIVE_MODEL_GRANT_FIELDS), proof


@router.post(
    "/model-runs/native-grant",
    auth=internal_token_auth,
    response=None,
    include_in_schema=False,
)
async def native_model_grant(request):
    try:
        values, proof = _native_model_grant_request(request.read(4097))
    except ValueError:
        response = JsonResponse({"error": "native_model_grant_invalid"}, status=400)
    else:
        message = "workspace:native-model-grant:v1\0" + "\0".join(values)
        expected = "hmac-sha256:" + hmac.digest(
            settings.AGENT_RUN_AUTHORIZATION_SIGNING_KEY.encode("utf-8"), message.encode("utf-8"), "sha256",
        ).hex()
        if hmac.compare_digest(proof, expected):
            response = await _resolve_native_model_grant(values, proof)
        else:
            response = JsonResponse({"error": "native_model_grant_proof_invalid"}, status=403)
    response.headers["Cache-Control"] = "no-store"
    return response


@model_database_call
def _resolve_native_model_grant(values, proof):
    run_id, authorization_ref, digest, lease_owner, provider_id = values
    denied = {"error": "native_model_authority_denied"}
    authorization = AgentRunAuthorization.objects.select_related(
        "agent_run__modelConfig__provider", "agent_run__session", "agent_run__environment",
    ).filter(id=authorization_ref, agent_run_id=run_id, digest=digest).first()
    if authorization is None or not agent_run_membership_is_current(authorization.agent_run):
        return JsonResponse(denied, status=409)
    run = authorization.agent_run
    payload = authorization.payload
    try:
        validate_agent_run_authorization_payload(payload)
        computed_digest = _validated_authorization_digest(payload)
        _verify_authorization_digest_signature(
            computed_digest, settings.AGENT_RUN_AUTHORIZATION_SIGNING_KEY,
            authorization.signature, schema=payload["schema"],
        )
    except ValueError:
        return JsonResponse(denied, status=409)
    if (computed_digest != digest or payload["id"] != authorization_ref
            or not agent_run_binding_matches(payload, run)
            or payload["thinkingMode"] != (run.thinkingMode or None)):
        return JsonResponse(denied, status=409)
    model = run.modelConfig
    provider = model.provider
    if provider is not None and (
        provider.workspace_id != run.workspace_id or not provider.enabled or provider.archivedAt is not None
    ):
        return JsonResponse(denied, status=409)
    selected = (
        provider is not None and provider.id == provider_id and run.session.purpose == "interactive"
        and model.resolvedApi == "openai-responses"
        and provider.template_id not in ("opencode_zen_go", "command_code_goat")
    )
    if not selected:
        if _current_model_lease(run, digest) == lease_owner:
            return HttpResponse(status=204)
        return JsonResponse(denied, status=409)
    with connection.cursor() as cursor:
        cursor.execute(NATIVE_MODEL_AUTHORITY_SQL, (*values, None, None))
        row = cursor.fetchone()
    if row is None:
        return JsonResponse(denied, status=409)
    stamp = row[0]
    authority = json.loads(stamp)
    try:
        validate_model_endpoint(authority["apiBase"])
    except ModelEndpointValidationError as error:
        return JsonResponse({"error": error.code}, status=409)
    try:
        credential = credential_for_model(model)
        if (authority["apiBase"] != model.resolvedApiBase
                or authority["credentialId"] != credential.id
                or authority["credentialVersion"] != credential.version):
            return JsonResponse(denied, status=409)
        token = decrypt_credential_secret(credential.encryptedSecret)
    except ModelProviderError:
        return JsonResponse({"error": "provider_secret_unavailable"}, status=409)
    except CredentialDecryptionError:
        return JsonResponse({"error": "provider_secret_decryption_failed"}, status=409)
    grant = {
        "schema": "workspace.native_model_grant.v1",
        "authorityDigest": "sha256:" + hashlib.sha256(stamp.encode("utf-8")).hexdigest(),
        "apiBase": authority["apiBase"],
        "model": authority["model"],
        "maxOutputTokens": authority["maxOutputTokens"],
        "thinkingMode": authority["thinkingMode"],
        "providerTimeoutMs": settings.MODEL_PROVIDER_TIMEOUT_SECONDS * 1000,
        "bearerToken": token,
    }
    return _seal_native_model_grant(grant, proof)


def _seal_native_model_grant(grant, proof):
    aad = proof.encode("utf-8")
    key = hmac.digest(
        settings.AGENT_RUN_AUTHORIZATION_SIGNING_KEY.encode("utf-8"),
        b"workspace:native-model-grant:reply:v1\0" + aad,
        "sha256",
    )
    nonce = secrets.token_bytes(12)
    plaintext = json.dumps(grant, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, aad)
    return JsonResponse({
        "schema": "workspace.native_model_grant.sealed.v1",
        "nonce": urlsafe_b64encode(nonce).rstrip(b"=").decode("ascii"),
        "ciphertext": urlsafe_b64encode(ciphertext).rstrip(b"=").decode("ascii"),
    })


def _model_failure_usage(error):
    if not isinstance(error, ModelProviderError) or error.usage is None:
        return {}
    return {"usage": {
        "inputTokens": error.usage["prompt_tokens"],
        "outputTokens": error.usage["completion_tokens"],
        "totalTokens": error.usage["total_tokens"],
        "promptCacheHitTokens": error.usage["prompt_cache_hit_tokens"],
        "promptCacheMissTokens": error.usage["prompt_cache_miss_tokens"],
    }}


async def _model_stream_response(source):
    """Carry provider failure facts to Runtime instead of presenting an EOF."""
    terminal_delivered = False
    try:
        async for event in source:
            terminal_delivered = terminal_delivered or event.startswith(b"event: result\n")
            yield event
    except Exception as error:
        if terminal_delivered:
            raise
        reason = safe_model_error_reason(error)
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,127}", reason):
            reason = "model_adapter_failed"
        failure = {
            "reasonType": reason,
            "httpStatus": error.httpStatus if isinstance(error, ModelProviderError) else None,
            **_model_failure_usage(error),
        }
        if isinstance(error, ModelProviderError) and error.providerMessage:
            failure["providerMessage"] = error.providerMessage
        if isinstance(error, ModelProviderError) and error.retryAfter is not None:
            failure["retryAfter"] = error.retryAfter
        if isinstance(error, ModelProviderError) and reason == "incomplete_output_token_limit":
            failure["truncatedToolCalls"] = error.truncatedToolCalls or []
            if error.lengthStop:
                failure["lengthStop"] = True
        yield encode_model_stream_event("error", failure)
    finally:
        await source.aclose()


@router.post(
    "/model-runs",
    auth=internal_token_auth,
    response=None,
    include_in_schema=False,
)
async def model_runs(request):
    # This authenticated transport carries inline base64 images. Bound its stream
    # locally instead of relaxing Django's body limit for every public endpoint.
    raw_body = request.read(MODEL_RUN_MAX_BODY_BYTES + 1)
    if len(raw_body) > MODEL_RUN_MAX_BODY_BYTES:
        return JsonResponse({"error": "model_run_request_too_large"}, status=413)
    try:
        body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({"error": "invalid_json"}, status=400)
    prepared = await _validate_model_run(body)
    if isinstance(prepared, JsonResponse):
        return prepared
    model_config_ref = prepared
    agent_run_id = str(body["agentRunId"])
    bind_agent_run(agent_run_id)
    binding = body.pop("sharedMaterialContext", None)
    lease_owner = body.pop("subagentLeaseOwner", None)
    dispatch = {"before_dispatch": _model_dispatch(body, binding, lease_owner)}
    if request.headers.get("Accept") == "text/event-stream":
        response = OwnedAsyncStreamingHttpResponse(
            _model_stream_response(stream_model_async(agent_run_id, model_config_ref, body, **dispatch)),
            content_type="text/event-stream",
        )
        response["Cache-Control"] = "no-cache"
        response["X-Accel-Buffering"] = "no"
        return response
    cancel_event = threading.Event()
    try:
        result = await sync_to_async(run_model, thread_sensitive=True)(
            agent_run_id=agent_run_id,
            model_config_ref=model_config_ref,
            request_body=body,
            cancel_event=cancel_event,
            **dispatch,
        )
    except ModelConfig.DoesNotExist:
        return JsonResponse({"error": "model_not_found"}, status=404)
    except Exception as error:
        failure = {
            "error": "model_run_failed",
            "reasonType": safe_model_error_reason(error),
            "httpStatus": error.httpStatus if isinstance(error, ModelProviderError) else None,
            **_model_failure_usage(error),
        }
        if isinstance(error, ModelProviderError) and error.providerMessage:
            failure["providerMessage"] = error.providerMessage
        if isinstance(error, ModelProviderError) and error.retryAfter is not None:
            failure["retryAfter"] = error.retryAfter
        if isinstance(error, ModelProviderError) and error.reasonType == "incomplete_output_token_limit":
            failure["truncatedToolCalls"] = error.truncatedToolCalls or []
            if error.partialContent:
                failure["partialContent"] = error.partialContent
            if error.lengthStop:
                failure["lengthStop"] = True
        return JsonResponse(
            failure,
            status=502,
        )
    finally:
        cancel_event.set()
    return JsonResponse(result)


@model_database_call
def _validate_model_run(body):
    if not isinstance(body, dict):
        return JsonResponse({"error": "invalid_json"}, status=400)
    if body.get("schema") != MODEL_RUN_SCHEMA:
        return JsonResponse({"error": "schema_mismatch"}, status=400)
    allowed_model_run_fields = {
        "schema",
        "agentRunId",
        "modelConfigRef",
        "thinkingMode",
        "authorizationRef",
        "authorizationDigest",
        "maxOutputTokens",
        "preparedPrompt",
        "sharedMaterialContext",
        "requestId",
        "subagentJobId",
        "subagentLeaseOwner",
    }
    unexpected_model_run_fields = sorted(set(body) - allowed_model_run_fields)
    if unexpected_model_run_fields:
        return JsonResponse(
            {
                "error": "model_run_fields_invalid",
                "fields": unexpected_model_run_fields,
            },
            status=400,
        )
    job_id = body.get("subagentJobId")
    lease_owner = body.get("subagentLeaseOwner")
    if "subagentJobId" in body or "subagentLeaseOwner" in body:
        try:
            require_opaque_ref("subagentJobId", job_id)
            if (len(job_id.encode("utf-8")) > 160 or not job_id.isprintable()
                    or not _valid_execution_lease_owner(lease_owner)):
                raise ValueError("invalid_subagent_dispatch")
        except ValueError:
            return JsonResponse({"error": "subagent_dispatch_fields_invalid"}, status=400)
    authorization_ref = str(body.get("authorizationRef", "")).strip()
    expected_authorization_digest = str(body.get("authorizationDigest", "")).strip()
    if not authorization_ref:
        return JsonResponse({"error": "agent_run_authorization_required"}, status=400)
    if not expected_authorization_digest:
        return JsonResponse(
            {"error": "agent_run_authorization_digest_required"},
            status=400,
        )
    authorization = AgentRunAuthorization.objects.select_related(
        "agent_run",
        "agent_run__modelConfig",
        "agent_run__session",
        "agent_run__environment",
    ).filter(
        id=authorization_ref,
        agent_run_id=str(body.get("agentRunId", "")),
        digest=expected_authorization_digest,
    ).first()
    if authorization is None:
        return JsonResponse({"error": "agent_run_authorization_not_found"}, status=404)
    if not agent_run_membership_is_current(authorization.agent_run):
        return JsonResponse({"error": "agent_run_authorization_not_found"}, status=404)
    try:
        validate_agent_run_authorization_payload(authorization.payload)
    except ValueError:
        return JsonResponse({"error": "agent_run_authorization_invalid"}, status=409)
    if _validated_authorization_digest(authorization.payload) != authorization.digest:
        return JsonResponse(
            {"error": "agent_run_authorization_digest_mismatch"},
            status=409,
        )
    if (
        not agent_run_binding_matches(authorization.payload, authorization.agent_run)
        or str(body.get("modelConfigRef", ""))
        != authorization.payload["modelConfigRef"]
        or body.get("thinkingMode") != authorization.payload["thinkingMode"]
    ):
        return JsonResponse(
            {"error": "agent_run_authorization_binding_mismatch"},
            status=409,
        )
    run = authorization.agent_run
    from app_core.workspace_resources import models_for_workspace
    if not models_for_workspace(run.workspace_id).filter(pk=run.modelConfig_id).exists():
        return JsonResponse({"error":"model_workspace_rejected"},status=409)
    if not _current_model_lease(run, authorization.digest, job_id, lease_owner):
        return JsonResponse({"error": "model_execution_lease_required"}, status=409)
    max_output_tokens = body.get("maxOutputTokens")
    if (
        not isinstance(max_output_tokens, int)
        or isinstance(max_output_tokens, bool)
        or max_output_tokens <= 0
        or max_output_tokens > authorization.agent_run.modelConfig.maxOutputTokens
    ):
        return JsonResponse({"error": "model_output_limit_mismatch"}, status=409)
    prepared_prompt = body.get("preparedPrompt")
    if not isinstance(prepared_prompt, dict):
        return JsonResponse({"error": "prepared_prompt_required"}, status=400)
    if prepared_prompt.get("schema") != "prepared_prompt.v1":
        return JsonResponse(
            {"error": "prepared_prompt_schema_invalid"},
            status=400,
        )
    unexpected_prepared_prompt_fields = sorted(
        set(prepared_prompt) - PREPARED_PROMPT_FIELDS
    )
    if unexpected_prepared_prompt_fields:
        return JsonResponse(
            {
                "error": "prepared_prompt_fields_invalid",
                "fields": unexpected_prepared_prompt_fields,
            },
            status=400,
        )
    if not isinstance(prepared_prompt.get("messages"), list):
        return JsonResponse(
            {"error": "prepared_prompt_messages_invalid"},
            status=400,
        )
    if not _valid_shared_material_binding(run, body, prepared_prompt["messages"]):
        return JsonResponse({"error": "shared_material_context_binding_invalid"}, status=400)
    if prepared_prompt.get("maxOutputTokens") != max_output_tokens:
        return JsonResponse(
            {"error": "prepared_prompt_output_limit_mismatch"},
            status=409,
        )
    try:
        validate_prepared_prompt(authorization.agent_run.modelConfig, body)
    except ModelProviderError as error:
        return JsonResponse({"error": error.reasonType}, status=400)
    return authorization.payload["modelConfigRef"]
