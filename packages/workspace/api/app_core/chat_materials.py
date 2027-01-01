"""Keep model-visible material results bound to the Web turn that requested them."""
from dataclasses import dataclass
from hashlib import sha256

from django.core.exceptions import ObjectDoesNotExist

from .assets import DeferredInputResolutionError
from .deferred_input import DeferredInputBindingError, verify_input_run
from .material_access import MaterialAccess
from .material_contract import KnowledgeError
from .material_delivery import replay_response
from .material_identity import canonical_json, processing_spec_digest
from .material_receipts import PROVIDER_ID, authorize_call, persist_receipt, replay_receipt
from .material_tool_catalog import MATERIAL_TOOL_CATALOG_DIGEST
from .material_tools import dispatch_material
from .models import MaterialProcessor, SessionEvent
from .shared_source_scope import shared_material_context
from .workspace_chat import append_locked, append_tool_result_locked
from .workspace_run_lease import guard_workspace_run


def _access(run, lease=None):
    processor = MaterialProcessor.objects.select_related("specification").get(name="document")
    spec = processor.specification.payload
    if processing_spec_digest(spec) != processor.specification_id:
        raise KnowledgeError("knowledge_specification_digest_mismatch")
    return MaterialAccess(run, spec, processor.specification_id, run.authorization.digest, workspace_lease=lease)


def _material_calls(run):
    return SessionEvent.objects.filter(
        session_id=run.session_id, payload__type="tool_call", payload__payload__providerId=PROVIDER_ID,
    )


def _history_after(run):
    # Both main and private summary receipts retain the clean boundary,
    # including turns that are subsequently interrupted.
    events = SessionEvent.objects.filter(session_id=run.session_id)
    after = events.filter(
        payload__type__in=("model_response", "workspace_compaction"), payload__payload__has_key="historyAfter",
    ).order_by("-sequence").values_list("payload__payload__historyAfter", flat=True).first() or 0
    calls = _material_calls(run).filter(
        sequence__gt=after, agent_run__status="completed",
    ).select_related(
        "agent_run__session", "agent_run__authorization", "agent_run__environment", "agent_run__user",
        "agent_run__runmaterialscope",
    ).order_by("sequence")
    selected = run.authorization.payload["materialScope"]["sharedSourceIds"]
    for call in calls:
        previous = call.agent_run
        try:
            verify_input_run(previous, previous.authorization.digest)
            sources = previous.runmaterialscope.shared_source_ids
            if set(sources).issubset(selected) and replay_response(_access(previous), call) is not None:
                continue
        except (DeferredInputBindingError, DeferredInputResolutionError, KnowledgeError, ObjectDoesNotExist):
            pass
        # Any later answer may summarize this material. Start clean once,
        # then retain subsequent turns without resurrecting this prefix.
        return events.filter(agent_run__status="completed").order_by("-sequence").values_list(
            "sequence", flat=True,
        ).first()
    return after


@dataclass(frozen=True)
class ChatMaterials:
    history_after: int
    sources: dict | None

    @classmethod
    def for_run(cls, run):
        sources = shared_material_context(run) if run.authorization.payload["materialScope"]["sharedSourceIds"] else None
        return cls(_history_after(run), sources)

    def recheck(self, run, *, pending=None):
        # A subsequent query can itself contain material copied from a previous result.
        if ChatMaterials.for_run(run) != self:
            raise KnowledgeError("material_search_refresh_required")
        access = None
        for call in _material_calls(run).filter(agent_run=run).exclude(pk=pending):
            access = access or _access(run)
            if replay_response(access, call) is None:
                raise ValueError("chat_tool_outcome_unknown")

    def execute(self, lease, call_id, name, arguments):
        # Session citations require a bounded identity even for long provider call IDs.
        key = "material:" + sha256(f"{lease.run_id}:{call_id}".encode()).hexdigest()
        identity = {"callId": key, "toolName": name}
        with guard_workspace_run(lease) as run:
            access = _access(run, lease)
            existing = run.events.filter(payload__payload__callId=key)
            prior = existing.exists()
            if not prior:
                self.recheck(run)
                append_locked(run, ("tool_call", {
                    **identity, "normalizedInput": arguments, "displayTarget": name,
                    "providerId": PROVIDER_ID, "toolContractDigest": MATERIAL_TOOL_CATALOG_DIGEST,
                }))
            call = authorize_call(access, key, name, arguments)

        def refresh():
            with guard_workspace_run(lease) as current:
                self.recheck(current, pending=call.pk)
                return _access(current, lease)

        # Never hold Session locks over network I/O. A prior intent can only
        # resume from its immutable snapshot, never issue another rerank.
        if not prior:
            dispatch_material(refresh, access, key, call, name, arguments)
        with guard_workspace_run(lease) as run:
            access = _access(run, lease)
            result = replay_response(access, call)
            if result is None:
                raise ValueError("chat_tool_outcome_unknown")
            projection = replay_receipt(access, call)
            if projection is None:
                projection = persist_receipt(access, call, name, result, include_ids=False)
            # jsonb need not preserve the original key order across a worker restart.
            text = canonical_json(projection).decode()
            previous = existing.filter(payload__type="tool_result").first()
            if previous is None:
                append_tool_result_locked(run, identity, text, summary=name)
            elif previous.payload["payload"]["modelContent"] != text:
                raise ValueError("material_receipt_replay_conflict")
            return text
