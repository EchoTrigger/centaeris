"""Persist one provider receipt per admitted Workspace model attempt."""
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
import re

from django.db import IntegrityError, connection, transaction
from django.utils import timezone

from .models import AgentRun, ModelRunLog, new_model_run_id


_COUNTERS = {
    "prompt_tokens": "promptTokens",
    "completion_tokens": "completionTokens",
    "total_tokens": "totalTokens",
    "prompt_cache_hit_tokens": "promptCacheHitTokens",
    "prompt_cache_miss_tokens": "promptCacheMissTokens",
    "cache_creation_input_tokens": "cacheCreationInputTokens",
    "reasoning_tokens": "reasoningTokens",
}


@dataclass(frozen=True, slots=True)
class ModelAttempt:
    id: str
    agent_run_id: str
    model_config_id: str
    workspace_id: str
    user_id: int
    admitted_at: datetime


def model_attempt(run: AgentRun) -> ModelAttempt:
    """Copy the authorized Run identity before dispatch, independent of later membership changes."""
    return ModelAttempt(new_model_run_id(), run.pk, run.modelConfig_id, run.workspace_id, run.user_id, timezone.now())


def attempt_fields(attempt: ModelAttempt) -> dict:
    return {
        "agentRunId": attempt.agent_run_id, "modelConfig_id": attempt.model_config_id,
        "workspaceId": attempt.workspace_id, "userId": attempt.user_id, "admittedAt": attempt.admitted_at,
    }


def receipt_counts(status: str, usage: dict | None, error: str) -> dict:
    if status not in ("success", "error", "cancelled") or not isinstance(error, str) or (
        error and (status == "success" or not re.fullmatch(r"[a-z][a-z0-9_]{0,159}", error))
    ):
        raise ValueError("model_receipt_invalid")
    if usage is None:
        usage = {}
    if not isinstance(usage, dict) or usage.keys() - _COUNTERS.keys() or any(
        value is not None and (type(value) is not int or not 0 <= value < 2**63)
        for value in usage.values()
    ):
        raise ValueError("model_usage_invalid")
    return {field: usage.get(key) for key, field in _COUNTERS.items()}


def reconcile_receipt(previous: ModelRunLog, identity: dict, counts: dict) -> ModelRunLog:
    """A late total may fill missing counters while preserving all known values."""
    if any(getattr(previous, name) != value for name, value in identity.items()):
        raise ValueError("model_receipt_conflict") from None
    changed = {name: value for name, value in counts.items() if getattr(previous, name) != value}
    if changed:
        if "totalTokens" not in changed or any(getattr(previous, name) is not None for name in changed):
            raise ValueError("model_receipt_conflict") from None
        for name, value in changed.items():
            setattr(previous, name, value)
        previous.save(update_fields=changed)
    return previous


def record_usage(
    attempt: ModelAttempt, *, status: str, usage: dict | None = None, error: str = "",
) -> ModelRunLog:
    counts = receipt_counts(status, usage, error)
    identity = {
        **attempt_fields(attempt), "estimatedTokens": None,
        "status": status, "receiptDigest": sha256(f"{status}\0{error}".encode()).hexdigest(),
    }
    try:
        # Keep the ordinary write to one INSERT. A caller's transaction needs a savepoint on conflict.
        with transaction.atomic() if connection.in_atomic_block else nullcontext():
            return ModelRunLog.objects.create(id=attempt.id, **identity, **counts, error=error)
    except IntegrityError:
        with transaction.atomic():
            previous = ModelRunLog.objects.select_for_update().filter(pk=attempt.id).first()
            if previous is None:
                raise
            return reconcile_receipt(previous, identity, counts)
