"""Read historical restart evidence. The original controller and job store are retired."""
from dataclasses import dataclass

REPRESENTATIVE = (("queued", "worker"), ("running", "runtime"), ("waiting", "worker"))


@dataclass(frozen=True)
class MatrixCell:
    state: str
    fault: str
    applicable: bool | None
    reason: str | None = None


MATRIX = tuple(
    MatrixCell(state, fault, (None if state == "waiting" and fault == "sandbox"
                              else fault != "sandbox" or state == "running"),
               ("a queued run has no live sandbox" if state == "queued" else
                "probe after reaching durable waiting; applicable only if the run still owns a sandbox")
               if fault == "sandbox" and state != "running" else None)
    for state in ("queued", "running", "waiting")
    for fault in ("api", "worker", "runtime", "sandbox")
)


def validate_fault_target(project: str, run_id: str, owned_run_ids) -> None:
    if project != "centaeris-perf":
        raise ValueError("restart matrix requires the isolated centaeris-perf project")
    if run_id not in set(owned_run_ids):
        raise ValueError("fault target is not owned by this experiment")


def verify_conservation(before: dict, after: dict) -> str:
    if after.get("status") != "completed":
        raise RuntimeError("synthetic run did not complete successfully")
    before_tools = before.get("committedToolFacts", {})
    after_tools = after.get("committedToolFacts", {})
    if any(after_tools.get(identity) != count for identity, count in before_tools.items()):
        raise RuntimeError("an already committed tool fact was lost or duplicated")
    if after.get("terminalEvents") != 1:
        raise RuntimeError("terminal event count is not exactly one")
    return "completed"


def snapshot_conservation(before: dict, after: dict) -> dict:
    before_events = {event["eventId"]: event for event in before["events"]}
    after_events = {event["eventId"]: event for event in after["events"]}
    if len(after_events) != len(after["events"]):
        raise RuntimeError("duplicate event identity observed")
    if any(after_events.get(identity) != event for identity, event in before_events.items()):
        raise RuntimeError("a committed pre-fault event was lost or changed")
    terminals = [event for event in after["events"]
                 if event.get("payload", {}).get("type") in
                 {"agent_run_completed", "agent_run_failed", "agent_run_interrupted"}]
    if after["run"]["status"] != "completed" or len(terminals) != 1 or \
            terminals[0]["payload"].get("type") != "agent_run_completed":
        raise RuntimeError("parent run terminal conservation failed")
    tool_facts = {}
    for event in after["events"]:
        wire = event.get("payload") or {}
        event_type = wire.get("type")
        semantic = wire.get("payload") if isinstance(wire.get("payload"), dict) else {}
        call_id = semantic.get("callId")
        if event_type in {"tool_call", "tool_result"} and call_id:
            key = f"{event_type}:{call_id}"
            tool_facts[key] = tool_facts.get(key, 0) + 1
    duplicates = {key: count for key, count in tool_facts.items() if count != 1}
    if duplicates:
        raise RuntimeError("duplicate parent tool event fact observed")
    call_ids = {key.split(":", 1)[1] for key in tool_facts if key.startswith("tool_call:")}
    result_ids = {key.split(":", 1)[1] for key in tool_facts if key.startswith("tool_result:")}
    if not call_ids or call_ids != result_ids:
        raise RuntimeError("parent tool call/result facts are absent or unpaired")
    return {"preFaultEventsPreserved": len(before_events), "terminalEvents": 1,
            "toolEventFacts": tool_facts,
            "externalSideEffectExactlyOnceEstablished": False}


def terminal_integrity(before: dict, after: dict) -> dict:
    before_events = {event["eventId"]: event for event in before["events"]}
    after_events = {event["eventId"]: event for event in after["events"]}
    if len(after_events) != len(after["events"]) or any(
            after_events.get(identity) != event for identity, event in before_events.items()):
        raise RuntimeError("terminal run lost, changed, or duplicated a committed event")
    terminals = [event for event in after["events"] if (event.get("payload") or {}).get("type")
                 in {"agent_run_completed", "agent_run_failed", "agent_run_interrupted"}]
    if len(terminals) != 1:
        raise RuntimeError("terminal run does not have exactly one terminal event")
    return {"preFaultEventsPreserved": len(before_events), "terminalEvents": 1,
            "terminalType": terminals[0]["payload"]["type"]}


def boundary_reached(snapshot: dict, state: str, run_id: str) -> bool:
    run = snapshot.get("run")
    if not run or run.get("status") in {"completed", "failed", "cancelled"}:
        return False
    lifecycle = next((j for j in snapshot.get("jobs", [])
                      if j.get("job_id") == f"agent_run.lifecycle:{run_id}"), None)
    if state == "queued":
        return bool(run.get("status") == "queued" and lifecycle and
                    lifecycle.get("status") == "queued")
    if state == "running":
        event_types = {event.get("payload", {}).get("type")
                       for event in snapshot.get("events", [])}
        durable_recovery = any(c.get("kind") == "recovery" and c.get("status") == "committed"
                               for c in snapshot.get("checkpoints", []))
        return bool(run.get("status") == "running" and lifecycle and
                    lifecycle.get("status") == "running" and
                    {"agent_run_execution_started", "model_request_started"} <= event_types and
                    durable_recovery)
    if state == "waiting":
        return bool(run.get("status") == "running" and lifecycle and
                    lifecycle.get("status") == "queued" and
                    any(c.get("kind") == "wait" and c.get("status") == "waiting" and
                        c.get("done_reason") == "runtime_job"
                        for c in snapshot.get("checkpoints", [])))
    raise ValueError(f"unsupported state boundary: {state}")


def matrix_plan():
    return [{"state": cell.state, "fault": cell.fault, "applicable": cell.applicable,
             "reason": cell.reason} for cell in MATRIX]
