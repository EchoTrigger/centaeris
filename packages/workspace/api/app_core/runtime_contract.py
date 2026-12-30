import hashlib
import hmac
import json
import unicodedata

from django.conf import settings

from .models import validate_thinking_mode
from .plugin_catalog import plugin_activation_for_workspace, validate_plugin_activation


AGENT_RUN_AUTHORIZATION_SCHEMA = "workspace.agent_run_authorization.v2"
WORKSPACE_ADMISSION_SCHEMA = "workspace.run_admission.v1"
RESOLVED_INPUT_SCHEMA = "runtime.resolved_input.v1"
DECLARED_INPUT_SCHEMA = "runtime.declared_input.v1"
AGENT_RUN_START_SCHEMA = "workspace.agent_run.start.v1"
MODEL_RUN_SCHEMA = "api.model.run.v1"
AGENT_RUN_AUTHORIZATION_FIELDS = {
    "schema",
    "id",
    "organizationId",
    "workspaceId",
    "userId",
    "sessionId",
    "agentRunId",
    "sessionWorkspace",
    "modelConfigRef",
    "thinkingMode",
    "artifactScopeRef",
    "assetRefs",
    "messageAssetRefs",
    "environmentProfile",
    "environmentProfileDigest",
    "pluginActivation",
}
WORKSPACE_ADMISSION_FIELDS = (AGENT_RUN_AUTHORIZATION_FIELDS - {
    "environmentProfile", "environmentProfileDigest",
}) | {"turnId", "membershipRef", "environmentId", "environmentPolicy", "materialScope"}
SESSION_WORKSPACE_FIELDS = {
    "generation",
    "snapshotSha256",
    "snapshotSizeBytes",
    "expandedSizeBytes",
    "fileCount",
}
DECLARED_INPUT_FIELDS = {
    "schema",
    "inputRef",
    "displayName",
    "contentType",
    "inputIdentity",
    "sizeBytes",
}
INPUT_IDENTITY_FIELDS = {"ownerKind", "ownerId", "generation", "sha256"}
RESOLVED_INPUT_FIELDS = {
    "schema",
    "inputRef",
    "objectRef",
    "ownerKind",
    "virtualPath",
    "displayName",
    "contentType",
    "sizeBytes",
    "sha256",
    "sourceVersion",
    "evidenceKind",
    "citationAllowed",
}
OWNER_KINDS = {"sourceObject", "userLibraryObject", "artifact"}
EVIDENCE_KINDS = {"workspaceSource", "userProvided", "generatedArtifact"}
MAX_DECLARED_INPUTS = 64
MAX_PROJECTED_INPUTS = 128


def build_agent_run_authorization_payload(
    agent_run,
    authorization_id: str,
    message_asset_refs: list[str] | None = None,
    *,
    image_digest: str,
    declared_inputs: list[dict] | None = None,
) -> dict:
    if not agent_run.session.workspaceBaselineKnown:
        raise ValueError("session_workspace_baseline_unavailable")
    payload = _authorization_claims(agent_run, authorization_id, message_asset_refs, declared_inputs)
    payload.update(
        schema=AGENT_RUN_AUTHORIZATION_SCHEMA,
        environmentProfile=agent_run.environment.environment_profile,
        environmentProfileDigest=agent_run.environment.environment_profile_digest,
    )
    validate_agent_run_authorization_payload(payload)
    return payload


def _authorization_claims(agent_run, authorization_id, message_asset_refs, declared_inputs):
    from .assets import deferred_input_refs

    if agent_run.session.purpose != "interactive":
        raise ValueError("agent_run_session_invalid")
    asset_refs = deferred_input_refs(agent_run) if declared_inputs is None else declared_inputs
    available_input_refs = {item["inputRef"] for item in asset_refs}
    normalized_message_asset_refs = sorted(set(message_asset_refs or []))
    if any(
        input_ref not in available_input_refs for input_ref in normalized_message_asset_refs
    ):
        raise ValueError("messageAssetRefs must reference authorized session assets")
    from .library_materials import personal_library_allowed, remap_library_attachments
    if personal_library_allowed(agent_run):
        asset_refs, normalized_message_asset_refs = remap_library_attachments(agent_run, asset_refs, normalized_message_asset_refs)
    return {
        "id": authorization_id,
        "organizationId": "default_org",
        "workspaceId": agent_run.workspace_id,
        "userId": str(agent_run.user_id),
        "sessionId": agent_run.session_id,
        "agentRunId": agent_run.id,
        "sessionWorkspace": _workspace_baseline(agent_run.session),
        "modelConfigRef": agent_run.modelConfig_id,
        "thinkingMode": agent_run.thinkingMode or None,
        "artifactScopeRef": f"artifact_scope_{agent_run.id}",
        "assetRefs": asset_refs,
        "messageAssetRefs": normalized_message_asset_refs,
        "pluginActivation": plugin_activation_for_workspace(agent_run.workspace),
    }


def _workspace_baseline(session):
    # A chat admission cannot certify the contents of an unknown directory.
    return session_workspace_for_session(session) if session.workspaceBaselineKnown else None


def _workspace_bindings(run, scope):
    from .session_environments import agent_run_environment_matches
    session = run.session
    if (
        run.allocation_state != "neverAllocated"
        or run.app_delegation_id or run.acting_app_id
        or session.purpose != "interactive"
        or session.owner_id != run.user_id or session.workspace_id != run.workspace_id
        or session.current_environment_id != run.environment_id
        or not agent_run_environment_matches(run)
    ):
        raise ValueError("workspace_admission_binding_invalid")
    environment = run.environment
    profile = environment.environment_profile
    resources = environment.resource_defaults if profile is None else profile["resources"]
    return {
        "turnId": run.turn_id,
        "membershipRef": run.membership_ref,
        "environmentId": run.environment_id,
        "environmentPolicy": {"network": environment.network, "resources": dict(resources)},
        "materialScope": {"personalLibrary": scope.personal_library, "sharedSourceIds": scope.shared_source_ids},
    }


def build_workspace_admission(run, authorization_id, message_asset_refs, declared_inputs, scope):
    return {
        "schema": WORKSPACE_ADMISSION_SCHEMA,
        **_authorization_claims(run, authorization_id, message_asset_refs, declared_inputs),
        **_workspace_bindings(run, scope),
    }


def workspace_admission_proof(payload):
    """Sign only the right to accept work. No image or controller authority is issued."""
    from .environment_resources import validate_environment_resources
    require_exact_fields(payload, WORKSPACE_ADMISSION_FIELDS, "workspace admission")
    if payload["schema"] != WORKSPACE_ADMISSION_SCHEMA:
        raise ValueError("workspace_admission_schema_invalid")
    for field in ("turnId", "membershipRef", "environmentId"):
        require_opaque_ref(field, payload[field])
    policy = payload["environmentPolicy"]
    require_exact_fields(policy, {"network", "resources"}, "environment policy")
    if policy["network"] not in ("disabled", "publicInternet"):
        raise ValueError("workspace_admission_network_invalid")
    validate_environment_resources(policy["resources"])
    scope = payload["materialScope"]
    require_exact_fields(scope, {"personalLibrary", "sharedSourceIds"}, "material scope")
    ids = scope["sharedSourceIds"]
    if type(scope["personalLibrary"]) is not bool or not isinstance(ids, list):
        raise ValueError("workspace_admission_scope_invalid")
    for source_id in ids:
        require_opaque_ref("sharedSourceId", source_id)
    if len(ids) != len(set(ids)):
        raise ValueError("workspace_admission_scope_invalid")
    _validate_authorization_contents(payload, policy["resources"])
    digest = _validated_authorization_digest(payload)
    key = settings.AGENT_RUN_AUTHORIZATION_SIGNING_KEY
    if not key:
        raise ValueError("AgentRun authorization signing key is required")
    mac = hmac.new(key.encode(), b"workspace:run-admission:v1\0" + digest.encode(), hashlib.sha256)
    return digest, "hmac-sha256:" + mac.hexdigest()


def validate_workspace_admission(run, *, authorization=None):
    """Use the locked Run at dispatch. Read the signed record and material scope anew."""
    from .models import AgentRunAuthorization, RunMaterialScope
    try:
        if authorization is None:
            authorization = AgentRunAuthorization.objects.get(agent_run_id=run.pk)
        scope = RunMaterialScope.objects.get(agent_run_id=run.pk)
    except (AgentRunAuthorization.DoesNotExist, RunMaterialScope.DoesNotExist) as exc:
        raise ValueError("workspace_admission_missing") from exc
    payload = authorization.payload
    digest, signature = workspace_admission_proof(payload)
    if digest != authorization.digest or not hmac.compare_digest(signature, authorization.signature):
        raise ValueError("workspace_admission_proof_invalid")
    expected = {
        "id": authorization.pk,
        "organizationId": "default_org",
        "agentRunId": run.pk,
        "workspaceId": run.workspace_id,
        "sessionId": run.session_id,
        "userId": str(run.user_id),
        "sessionWorkspace": _workspace_baseline(run.session),
        "modelConfigRef": run.modelConfig_id,
        "thinkingMode": run.thinkingMode or None,
        "artifactScopeRef": f"artifact_scope_{run.pk}",
        **_workspace_bindings(run, scope),
    }
    if any(payload[key] != value for key, value in expected.items()):
        raise ValueError("workspace_admission_binding_invalid")


def session_workspace_for_session(session) -> dict:
    return {
        "generation": session.workspaceGeneration,
        "snapshotSha256": session.workspaceSnapshotSha256,
        "snapshotSizeBytes": session.workspaceSnapshotSizeBytes,
        "expandedSizeBytes": session.workspaceExpandedSizeBytes,
        "fileCount": session.workspaceFileCount,
    }


def authorization_digest(payload: dict) -> str:
    validate_agent_run_authorization_payload(payload)
    return _validated_authorization_digest(payload)


def _validated_authorization_digest(payload: dict) -> str:
    canonical = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    )
    return f"sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"


def authorization_signature(payload: dict, signing_key: str) -> str:
    if not signing_key:
        raise ValueError("AgentRun authorization signing key is required")
    digest = authorization_digest(payload)
    return _authorization_signature_for_digest(digest, signing_key, schema=payload["schema"])


def _authorization_signature_for_digest(digest: str, signing_key: str, *, schema=AGENT_RUN_AUTHORIZATION_SCHEMA) -> str:
    if schema != AGENT_RUN_AUTHORIZATION_SCHEMA:
        raise ValueError("agent_run_authorization_schema_mismatch")
    if not signing_key:
        raise ValueError("AgentRun authorization signing key is required")
    signature = hmac.new(
        signing_key.encode("utf-8"),
        ("workspace:agent-run-authorization:v2\0" + digest).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"hmac-sha256:{signature}"


def verify_agent_run_authorization_signature(
    payload: dict, signing_key: str, signature: str
) -> None:
    if not signing_key:
        raise ValueError("AgentRun authorization signing key is required")
    _verify_authorization_digest_signature(authorization_digest(payload), signing_key, signature, schema=payload["schema"])


def _verify_authorization_digest_signature(digest: str, signing_key: str, signature: str, *, schema=AGENT_RUN_AUTHORIZATION_SCHEMA) -> None:
    # Internal consumers pass the digest they just computed from a validated payload,
    # never an unverified digest from a request.
    if not hmac.compare_digest(_authorization_signature_for_digest(digest, signing_key, schema=schema), signature):
        raise ValueError("AgentRunAuthorization signature mismatch")


def agent_run_binding_matches(payload: dict, agent_run, *, session=None) -> bool:
    from .session_environments import agent_run_environment_matches
    environment = agent_run.environment
    if (environment.environment_profile != payload.get("environmentProfile")
            or environment.environment_profile_digest != payload.get("environmentProfileDigest")):
        return False
    if authorization_network(payload) != environment.network:
        return False
    if agent_run.session.purpose != "interactive":
        return False
    return (
        payload["agentRunId"] == agent_run.id
        and payload["workspaceId"] == agent_run.workspace_id
        and payload["sessionId"] == agent_run.session_id
        and payload["userId"] == str(agent_run.user_id)
        and payload["modelConfigRef"] == agent_run.modelConfig_id
        and agent_run_environment_matches(agent_run, session=session)
    )


def validate_agent_run_authorization_payload(payload: dict) -> None:
    if not isinstance(payload, dict):
        raise ValueError("agent_run_authorization_schema_mismatch")
    if payload.get("schema") != AGENT_RUN_AUTHORIZATION_SCHEMA:
        raise ValueError("agent_run_authorization_schema_mismatch")
    require_exact_fields(payload, AGENT_RUN_AUTHORIZATION_FIELDS, "AgentRun authorization")
    from .environment_profile import environment_profile_digest
    if environment_profile_digest(payload["environmentProfile"]) != payload["environmentProfileDigest"]:
        raise ValueError("environment_profile_digest_invalid")
    _validate_authorization_contents(payload, payload["environmentProfile"]["resources"])


def _validate_authorization_contents(payload, resources):
    for name in [
        "id",
        "organizationId",
        "workspaceId",
        "userId",
        "sessionId",
        "agentRunId",
        "modelConfigRef",
        "artifactScopeRef",
    ]:
        require_opaque_ref(name, payload[name])
    if payload["thinkingMode"] is not None:
        validate_thinking_mode(payload["thinkingMode"])
    if payload["schema"] != WORKSPACE_ADMISSION_SCHEMA or payload["sessionWorkspace"] is not None:
        validate_session_workspace(payload["sessionWorkspace"])
    asset_refs = payload["assetRefs"]
    if not isinstance(asset_refs, list):
        raise ValueError("assetRefs must be a list")
    if len(asset_refs) > MAX_DECLARED_INPUTS:
        raise ValueError("assetRefs must contain at most 64 direct inputs")
    for item in asset_refs:
        validate_declared_input(item)
    input_refs = [item["inputRef"] for item in asset_refs]
    if input_refs != sorted(set(input_refs)):
        raise ValueError("declared inputs must be sorted by unique inputRef")
    message_asset_refs = payload["messageAssetRefs"]
    if (
        not isinstance(message_asset_refs, list)
        or any(not isinstance(input_ref, str) for input_ref in message_asset_refs)
        or message_asset_refs != sorted(set(message_asset_refs))
        or any(input_ref not in set(input_refs) for input_ref in message_asset_refs)
    ):
        raise ValueError("messageAssetRefs must be sorted unique authorized inputRefs")
    validate_plugin_activation(payload["pluginActivation"])
    if sum(item["sizeBytes"] for item in asset_refs) > resources["workspaceBytes"] // 2:
        raise ValueError("declared inputs must fit within half of workspaceBytes")


def authorization_network(payload: dict) -> str:
    validate_agent_run_authorization_payload(payload)
    return payload["environmentProfile"]["network"]


def validate_session_workspace(payload: dict) -> None:
    require_exact_fields(payload, SESSION_WORKSPACE_FIELDS, "session workspace")
    for name in [
        "generation",
        "snapshotSizeBytes",
        "expandedSizeBytes",
        "fileCount",
    ]:
        value = payload[name]
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ValueError(f"sessionWorkspace.{name} must be a non-negative integer")
    is_empty_snapshot = (
        payload["snapshotSha256"] == ""
        and payload["snapshotSizeBytes"] == 0
        and payload["expandedSizeBytes"] == 0
        and payload["fileCount"] == 0
    )
    if payload["generation"] == 0 and not is_empty_snapshot:
        raise ValueError("sessionWorkspace generation zero requires an empty snapshot")
    if is_empty_snapshot:
        return
    require_sha256("sessionWorkspace.snapshotSha256", payload["snapshotSha256"])
    if payload["snapshotSizeBytes"] == 0 or payload["fileCount"] == 0:
        raise ValueError(
            "sessionWorkspace non-empty snapshot requires size and fileCount"
        )


def validate_declared_input(payload: dict) -> None:
    require_exact_fields(payload, DECLARED_INPUT_FIELDS, "declared input")
    if payload["schema"] != DECLARED_INPUT_SCHEMA:
        raise ValueError("declared_input_schema_mismatch")
    require_opaque_ref("inputRef", payload["inputRef"])
    require_string("displayName", payload["displayName"])
    require_string("contentType", payload["contentType"])
    identity = payload["inputIdentity"]
    require_exact_fields(identity, INPUT_IDENTITY_FIELDS, "input identity")
    if identity["ownerKind"] not in OWNER_KINDS:
        raise ValueError(f"unsupported ownerKind: {identity['ownerKind']}")
    require_opaque_ref("ownerId", identity["ownerId"])
    if (
        not isinstance(identity["generation"], int)
        or isinstance(identity["generation"], bool)
        or identity["generation"] <= 0
    ):
        raise ValueError("input identity generation must be positive")
    require_sha256("inputIdentity.sha256", identity["sha256"])
    if (
        not isinstance(payload["sizeBytes"], int)
        or isinstance(payload["sizeBytes"], bool)
        or not 0 <= payload["sizeBytes"] <= 64 * 1024 * 1024
    ):
        raise ValueError("declared input sizeBytes exceeds direct input policy")


def require_sha256(name: str, value) -> None:
    if not isinstance(value, str) or not value.startswith("sha256:"):
        raise ValueError(f"{name} must use sha256:<hex> format")
    digest = value.removeprefix("sha256:")
    if len(digest) != 64 or any(
        character not in "0123456789abcdef" for character in digest
    ):
        raise ValueError(f"{name} must contain 64 lowercase hexadecimal characters")


def validate_resolved_input(payload: dict) -> None:
    require_exact_fields(payload, RESOLVED_INPUT_FIELDS, "resolved input")
    if payload["schema"] != RESOLVED_INPUT_SCHEMA:
        raise ValueError("resolved_input_schema_mismatch")
    require_opaque_ref("inputRef", payload["inputRef"])
    require_opaque_ref("objectRef", payload["objectRef"])
    require_string("displayName", payload["displayName"])
    require_string("contentType", payload["contentType"])
    require_string("sourceVersion", payload["sourceVersion"])
    if payload["ownerKind"] not in OWNER_KINDS:
        raise ValueError(f"unsupported ownerKind: {payload['ownerKind']}")
    if payload["evidenceKind"] not in EVIDENCE_KINDS:
        raise ValueError(f"unsupported evidenceKind: {payload['evidenceKind']}")
    if not isinstance(payload["citationAllowed"], bool):
        raise ValueError("citationAllowed must be a boolean")
    if (
        not isinstance(payload["sizeBytes"], int)
        or isinstance(payload["sizeBytes"], bool)
        or payload["sizeBytes"] < 0
    ):
        raise ValueError("sizeBytes must be a non-negative integer")
    validate_virtual_path(payload["virtualPath"])
    sha256 = payload["sha256"]
    if not isinstance(sha256, str) or not sha256.startswith("sha256:"):
        raise ValueError("sha256 must use sha256:<hex> format")
    digest = sha256.removeprefix("sha256:")
    if len(digest) != 64 or any(
        character not in "0123456789abcdef" for character in digest
    ):
        raise ValueError("sha256 must contain 64 lowercase hexadecimal characters")


def validate_virtual_path(value) -> None:
    require_string("virtualPath", value)
    if "\\" in value or ":" in value or value.startswith("/"):
        raise ValueError("virtualPath must be a relative POSIX path")
    if any(part in {"", ".", ".."} for part in value.split("/")):
        raise ValueError("virtualPath must not contain dot or parent components")
    if any(unicodedata.category(character).startswith("C") for character in value):
        raise ValueError("virtualPath must not contain control characters")


def require_exact_fields(payload, expected: set[str], label: str) -> None:
    if not isinstance(payload, dict):
        raise ValueError(f"{label} must be an object")
    fields = set(payload)
    if fields != expected:
        missing = sorted(expected - fields)
        unknown = sorted(fields - expected)
        raise ValueError(
            f"{label} fields mismatch: missing={missing}, unknown={unknown}"
        )


def require_string(name: str, value) -> None:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(f"{name} is required without outer whitespace")
    if unicodedata.normalize("NFC", value) != value:
        raise ValueError(f"{name} must use NFC Unicode normalization")


def require_opaque_ref(name: str, value) -> None:
    require_string(name, value)
    if "/" in value or "\\" in value:
        raise ValueError(f"{name} must be an opaque ref, not a path")
