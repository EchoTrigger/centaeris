"""Evaluate a scoped snapshot outside the write transaction, then verify it under the provider lock."""
import atexit
from concurrent.futures import Future
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import datetime
from itertools import batched
import logging
from threading import BoundedSemaphore, Lock, Thread
from time import monotonic
from uuid import UUID

from django.db import DatabaseError, connection
from django.db.models import F, Q
from django.db.models.functions import Greatest
from pydantic import BaseModel, ConfigDict, Field

from .identity_cel_basic import BasicRule
from .identity_cel_contract import CelBatch, CelInvalid, CelUnavailable
from .identity_cel_worker import CelPool
from .identity_contract import SsoRejected
from .models import IdentityGroupRule, WorkspaceMembership


_POOL_LOCK = Lock()
# Bound concurrent callers during startup just as CelPool bounds active and queued work.
_STARTING = BoundedSemaphore(5)
_resources = ExitStack()
_pool = None
_UNAVAILABLE = "identity_group_evaluator_unavailable"


def _start(future, resources, deadline):
    # Pool startup and the cleanup of a failed process can both block the caller.
    # All concurrent requests await the same attempt, each with its own deadline.
    try:
        worker = resources.enter_context(CelPool(startup_timeout=deadline - monotonic()))
    except Exception:
        future.set_exception(CelUnavailable(_UNAVAILABLE))
    else:
        future.set_result(worker)


def _evaluator(deadline):
    global _pool
    if deadline <= monotonic() or not _STARTING.acquire(blocking=False):
        raise CelUnavailable(_UNAVAILABLE)
    try:
        if not _POOL_LOCK.acquire(timeout=max(0, deadline - monotonic())):
            raise CelUnavailable(_UNAVAILABLE)
        try:
            if _pool is None or (_pool.done() and _pool.exception()):
                startup = Future()
                try:
                    Thread(target=_start, args=(startup, _resources, deadline)).start()
                except RuntimeError:
                    raise CelUnavailable(_UNAVAILABLE) from None
                if _pool is None:
                    atexit.register(close_evaluator)
                _pool = startup
            future = _pool
        finally:
            _POOL_LOCK.release()
        try:
            return future.result(timeout=deadline - monotonic())
        except (TimeoutError, CelUnavailable):
            raise CelUnavailable(_UNAVAILABLE) from None
    finally:
        _STARTING.release()


def close_evaluator():
    global _pool, _resources
    with _POOL_LOCK:
        atexit.unregister(close_evaluator)
        future, resources = _pool, _resources
        _pool, _resources = None, ExitStack()
    if future is not None:
        try:
            future.result()
        except CelUnavailable:
            pass
        resources.close()


def warm_evaluator():
    # New rules can still appear after startup. A failed warmup must not disable
    # independent login paths, administrative revocations or directory removals.
    try:
        if IdentityGroupRule.objects.filter(
            directory_group__isnull=True, definition__state="active", provider__enabled=True,
        ).exists():
            _evaluator(monotonic() + 3)
    except (DatabaseError, CelUnavailable):
        logging.getLogger(__name__).warning(_UNAVAILABLE)
    finally:
        if not connection.in_atomic_block:
            connection.close()


def evaluate_batch(batch: CelBatch, *, deadline=None) -> tuple[bool, ...]:
    if deadline is None:
        deadline = monotonic() + 3
    pool = _evaluator(deadline)
    return pool.evaluate(batch, timeout=deadline - monotonic())


def referenced_fields(batch: CelBatch, *, deadline) -> frozenset[str]:
    pool = _evaluator(deadline)
    return pool.referenced_fields(batch, timeout=deadline - monotonic())


class PlanChanged(Exception):
    """Retry the optimistic read only after releasing the write locks."""


@dataclass(frozen=True, slots=True, repr=False)
class PublishedRule:
    pk: UUID
    definition_id: UUID
    workspace_id: str
    target_id: str
    published_at: datetime | None
    activated_at: datetime | None
    mode: str
    conditions: dict
    version: int


def _scoped(rules):
    return rules.filter(
        definition__provider_id=F("provider_id"), definition__version__gte=F("version"),
        definition__workspace_id=F("target__group__workspace_id"),
        target__group__kind="custom", target__group__workspace__status="active",
    )


def published_rules(rules) -> tuple[PublishedRule, ...]:
    # PostgreSQL GREATEST ignores NULL. Migrated rules can predate both cutoffs.
    rows = _scoped(rules).filter(definition__state="active", definition__deleted_at=None).values_list(
        "pk", "definition_id", "definition__workspace_id", "target_id",
        Greatest("published_at", "definition__revoked_at"), "definition__published_at",
        "mode", "conditions", "definition__version",
    )
    return tuple(PublishedRule(*row) for row in rows)


def _rules(provider, user_id, restore_identity=None):
    if not provider.allowed_attributes:
        return IdentityGroupRule.objects.none()
    rules = IdentityGroupRule.objects.filter(
        provider_id=provider.provider_id, directory_group__isnull=True,
    ).order_by("pk")
    if provider.workspace_ids is not None:
        rules = rules.filter(definition__workspace_id__in=provider.workspace_ids)
    if user_id is None:
        # A successful first admission can create membership only in this workspace.
        return rules.filter(definition__workspace_id=provider.target_workspace_id)
    memberships = WorkspaceMembership.objects.filter(user_id=user_id)
    if restore_identity:
        memberships = WorkspaceMembership.all_objects.filter(
            Q(suspended_at__isnull=True) | Q(provisioned_by=restore_identity), user_id=user_id,
        )
    return rules.filter(definition__workspace_id__in=memberships.values("workspace_id"))


@dataclass(frozen=True, slots=True, repr=False)
class GroupPlan:
    rules: tuple[PublishedRule, ...] = ()
    matched_ids: frozenset[UUID] = frozenset()

    def check_current(self, provider, workspace_ids):
        """Recheck immutable execution IDs and publication versions in the locked membership scope."""
        if not provider.allowed_attributes:
            return set()
        rules = IdentityGroupRule.objects.filter(
            provider_id=provider.provider_id, directory_group__isnull=True,
            definition__workspace_id__in=workspace_ids,
        )
        rows = _scoped(rules).order_by("pk").values_list(
            "id", "definition__version", "definition__workspace_id", "definition__state", "definition__deleted_at",
        )
        # Reactivation may keep execution IDs, but always changes the version.
        current = tuple((pk, version) for pk, version, _, state, deleted in rows if state == "active" and not deleted)
        if current != tuple((rule.pk, rule.version) for rule in self.rules):
            raise PlanChanged()
        # A newer observation still supersedes frozen evidence on a later reactivation.
        return {workspace for _, _, workspace, _, _ in rows}


class AdvancedConditions(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    expression: str = Field(min_length=1, max_length=2048, repr=False)
    policy_version: int = Field(alias="policyVersion", ge=1, le=1)


def _predicate(rule):
    if rule.mode == "basic":
        return BasicRule.model_validate(rule.conditions)
    if rule.mode == "advanced":
        return AdvancedConditions.model_validate(rule.conditions).expression
    raise CelInvalid("identity_group_expression_invalid")


def prepare_plan(principal, provider, user_id, *, restore_identity=None, deadline=None):
    """Only rule data and projected facts enter the worker, never a member or subject."""
    rules = published_rules(_rules(provider, user_id, restore_identity))
    if not rules:
        return GroupPlan()
    if deadline is None:
        deadline = monotonic() + 3
    try:
        unique = {}
        for rule in rules:
            first = unique.setdefault(rule.definition_id, rule)
            if rule.mode != first.mode or rule.conditions != first.conditions:
                raise CelInvalid("identity_group_expression_invalid")
        matched = set()
        # The transport limit applies per submission. A source can cover multiple
        # workspaces whose individual rule sets are valid but exceed it together.
        for chunk in batched(unique.values(), 512):
            predicates = [_predicate(rule) for rule in chunk]
            fields = frozenset().union(*(p.attributes for p in predicates if isinstance(p, BasicRule)))
            advanced = tuple(p for p in predicates if isinstance(p, str))
            if advanced:
                request = CelBatch(advanced, (), provider.allowed_attributes, provider.revision)
                fields |= referenced_fields(request, deadline=deadline)
            projected = replace(
                principal, attributes=tuple(pair for pair in principal.attributes if pair[0] in fields),
                invalid_attributes=principal.invalid_attributes & fields,
            )
            decisions = evaluate_batch(CelBatch.from_identity(predicates, projected, provider), deadline=deadline)
            matched.update(rule.definition_id for rule, result in zip(chunk, decisions, strict=True) if result)
        return GroupPlan(rules, frozenset(rule.pk for rule in rules if rule.definition_id in matched))
    except (ValueError, CelUnavailable):
        raise SsoRejected(_UNAVAILABLE, 503) from None
