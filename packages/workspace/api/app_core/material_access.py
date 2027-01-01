"""Per-request material authorization and current input binding.

The transport authenticates its caller before constructing MaterialAccessContext.
This context is not an authentication token and must never be taken from model
arguments. Authorize each request; do not cache MaterialAccess across tool calls.
Input resolution retains current permission, signature and source identity checks.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from .assets import DeferredInputResolutionError
from .delegated_execution import ChildExecution
from .deferred_input import DeferredInputBindingError, input_storage_batch, verify_input_run
from .material_contract import BoundInput, KnowledgeError
from .material_identity import processing_spec_digest, representation_id
from .models import AgentRun, SessionAssetLink
from .runtime_contract import authorization_digest
from .workspace_access import agent_run_membership_is_current
from .shared_materials import SHARED_REF_PREFIX, resolve_shared_input, is_unavailable_attachment_from_selected_source


if TYPE_CHECKING:
    from .workspace_run_lease import WorkspaceRunLease


@dataclass(frozen=True)
class MaterialAccessContext:
    agent_run_id: str
    authorization_digest: str
    processing_specification: dict
    spec_digest: str
    child: ChildExecution | None = None


@dataclass(frozen=True)
class MaterialAccess:
    agent_run: AgentRun
    processing_specification: dict
    spec_digest: str
    authorization_digest: str
    child: ChildExecution | None = None
    workspace_lease: "WorkspaceRunLease | None" = None


def authorize_context(context: MaterialAccessContext) -> MaterialAccess:
    access = authorize_material_access(context)
    try:
        verify_input_run(access.agent_run, context.authorization_digest)
    except (DeferredInputBindingError, DeferredInputResolutionError) as error:
        raise KnowledgeError("knowledge_authorization_mismatch", 403) from error
    return access


def authorize_material_access(context: MaterialAccessContext) -> MaterialAccess:
    try:
        agent_run = AgentRun.objects.select_related("authorization", "user", "environment", "session").get(id=context.agent_run_id)
    except (KeyError, AgentRun.DoesNotExist) as error:
        raise KnowledgeError("knowledge_agent_run_not_found", 404) from error
    if not agent_run_membership_is_current(agent_run):
        raise KnowledgeError("knowledge_authorization_mismatch", 403)
    authorization = agent_run.authorization
    if (
        authorization_digest(authorization.payload) != authorization.digest
        or context.authorization_digest != authorization.digest
    ):
        raise KnowledgeError("knowledge_authorization_mismatch", 403)
    specification = context.processing_specification
    spec_digest = processing_spec_digest(specification)
    if context.spec_digest != spec_digest:
        raise KnowledgeError("knowledge_specification_digest_mismatch")
    if context.child and not context.child.current(agent_run, authorization.digest):
        raise KnowledgeError("knowledge_authorization_mismatch", 403)
    return MaterialAccess(agent_run, specification, spec_digest, authorization.digest, context.child)


def declared_inputs_for_run(agent_run):
    declared = {item["inputRef"]: item for item in agent_run.authorization.payload["assetRefs"]}
    return declared


def _discovered_input(run, digest, ref, *, include_content, authority_only=False):
    from .note_content import note_revision_body_identity_is_enforced
    from .library_materials import resolve_library_input
    try:
        result = (resolve_shared_input(run, digest, ref, include_content=include_content)
                  if ref.startswith(SHARED_REF_PREFIX)
                  else resolve_library_input(
                      run, ref, include_content=include_content,
                      include_note_body=not authority_only or not note_revision_body_identity_is_enforced(),
                  ))
        if result is None and SessionAssetLink.objects.filter(session_id=run.session_id, pk=ref).exists():
            resolved, source = input_storage_batch(run, digest, authority_only=authority_only or not include_content)(ref)
            return resolved, source if include_content else None, _input_owner(run, ref, resolved), True
    except DeferredInputResolutionError as error:
        raise KnowledgeError(error.errorCode, 403) from error
    except DeferredInputBindingError as error:
        raise KnowledgeError("knowledge_input_binding_invalid") from error
    if result is None:
        raise KnowledgeError("knowledge_input_not_authorized", 403)
    return *result, False


def binding_requests_for_refs(access, refs):
    from .library_materials import input_identity
    declared = declared_inputs_for_run(access.agent_run)
    requests = []
    for ref in refs:
        if ref in declared:
            identity = declared[ref]["inputIdentity"]
        else:
            resolved, _, _, _ = _discovered_input(
                access.agent_run, access.authorization_digest, ref, include_content=False)
            identity = input_identity(resolved)
        requests.append({"inputRef": ref, "representationId": representation_id(identity, access.spec_digest)})
    return requests


def bind_inputs(agent_run, digest: str, requests: list, spec_digest: str, *,
                skip_unavailable_shared_attachments=False, authority_only=False) -> list[BoundInput]:
    if not isinstance(requests, list):
        raise KnowledgeError("knowledge_inputs_invalid", 400)
    input_refs = []
    for request in requests:
        if (
            not isinstance(request, dict)
            or set(request) != {"inputRef", "representationId"}
            or not isinstance(request["inputRef"], str)
            or not request["inputRef"].strip()
        ):
            raise KnowledgeError("knowledge_input_fields_invalid", 400)
        input_refs.append(request["inputRef"])
    if len(set(input_refs)) != len(input_refs):
        raise KnowledgeError("knowledge_inputs_invalid", 400)
    declared_by_ref = declared_inputs_for_run(agent_run)
    bound = []
    resolve_storage = None
    for request in requests:
        declared = declared_by_ref.get(request["inputRef"])
        if declared is None:
            from .library_materials import input_identity
            resolved, source, owner, is_attachment = _discovered_input(
                agent_run, digest, request["inputRef"], include_content=True, authority_only=authority_only)
            identity = input_identity(resolved)
            expected = representation_id(identity, spec_digest)
            if request["representationId"] != expected:
                raise KnowledgeError("knowledge_representation_binding_mismatch")
            bound.append(BoundInput(resolved, source, owner, identity, expected, is_attachment=is_attachment))
            continue
        identity = declared["inputIdentity"]
        expected = representation_id(identity, spec_digest)
        if request["representationId"] != expected:
            raise KnowledgeError("knowledge_representation_binding_mismatch")
        try:
            if resolve_storage is None:
                resolve_storage = input_storage_batch(agent_run, digest, authority_only=authority_only)
            resolved, storage_key = resolve_storage(request["inputRef"])
        except DeferredInputResolutionError as error:
            if skip_unavailable_shared_attachments and is_unavailable_attachment_from_selected_source(agent_run, declared, error.errorCode):
                continue
            raise KnowledgeError(error.errorCode) from error
        except DeferredInputBindingError as error:
            raise KnowledgeError("knowledge_input_binding_invalid") from error
        owner = _input_owner(agent_run, request["inputRef"], resolved)
        bound.append(BoundInput(resolved, storage_key, owner, identity, expected, is_attachment=True))
    return bound


def _input_owner(agent_run, input_ref: str, resolved: dict):
    from .models import UserLibraryObject
    if resolved.get("ownerKind") == "userLibraryObject":
        try:
            return UserLibraryObject.objects.get(pk=resolved["objectRef"], owner_id=agent_run.user_id)
        except UserLibraryObject.DoesNotExist:
            raise KnowledgeError("knowledge_input_not_authorized", 403) from None
    try:
        link = SessionAssetLink.objects.select_related(
            "sourceObject", "userLibraryObject", "artifact"
        ).get(id=input_ref, session=agent_run.session, workspace=agent_run.workspace)
    except SessionAssetLink.DoesNotExist as error:
        raise KnowledgeError("knowledge_input_not_authorized", 403) from error
    owner = link.sourceObject or link.userLibraryObject or link.artifact
    if owner is None or owner.id != resolved["objectRef"]:
        raise KnowledgeError("knowledge_input_binding_invalid")
    return owner
