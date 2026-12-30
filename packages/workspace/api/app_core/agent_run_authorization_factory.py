from django.conf import settings

from .models import AgentRunAuthorization, AgentRun, RunMaterialScope, new_agent_run_authorization_id
from .plugin_catalog import plugin_lifecycle_lock
from .runtime_contract import (
    build_agent_run_authorization_payload,
    build_workspace_admission,
    workspace_admission_proof,
    authorization_digest,
    authorization_signature,
)
from .workspace_access import agent_run_membership_is_current
from .session_environments import agent_run_environment_matches


def create_agent_run_authorization(
    agent_run: AgentRun,
    message_asset_refs: list[str] | None = None,
    *,
    image_digest: str | None,
    declared_inputs: list[dict] | None = None,
    personal_library: bool = False,
    shared_source_ids: tuple[str, ...] = (),
) -> AgentRunAuthorization:
    if (image_digest is None) != (agent_run.allocation_state == "neverAllocated"):
        raise ValueError("agent_run_authorization_allocation_mismatch")
    with plugin_lifecycle_lock():
        if shared_source_ids and (agent_run.session.purpose != "interactive" or agent_run.app_delegation_id):
            raise ValueError("shared_source_scope_forbidden")
        if not agent_run_membership_is_current(agent_run):
            raise ValueError("AgentRun WorkspaceMembership is no longer current")
        if not agent_run_environment_matches(agent_run):
            raise ValueError("AgentRun environment binding mismatch")
        if image_digest is not None and not agent_run.session.workspaceBaselineKnown:
            raise ValueError("session_workspace_baseline_unavailable")
        if image_digest is not None:
            from .environment_profile import freeze_run_environment_profile
            freeze_run_environment_profile(agent_run, image_digest)
        scope = RunMaterialScope.objects.create(
            agent_run=agent_run, personal_library=personal_library, shared_source_ids=list(shared_source_ids),
        )
        authorization_id = new_agent_run_authorization_id()
        if image_digest is None:
            payload = build_workspace_admission(agent_run, authorization_id, message_asset_refs, declared_inputs, scope)
            digest, signature = workspace_admission_proof(payload)
        else:
            payload = build_agent_run_authorization_payload(
                agent_run, authorization_id, message_asset_refs,
                image_digest=image_digest, declared_inputs=declared_inputs,
            )
            digest = authorization_digest(payload)
            signature = authorization_signature(payload, settings.AGENT_RUN_AUTHORIZATION_SIGNING_KEY)
        return AgentRunAuthorization.objects.create(
            id=authorization_id,
            agent_run=agent_run,
            payload=payload,
            digest=digest,
            signature=signature,
        )
