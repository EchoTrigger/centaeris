"""Process-local CEL workers shared by sign-in, sync and the group rule editor."""
import atexit
from contextlib import ExitStack
import threading

from .identity_cel_contract import CelBatch, CelUnavailable
from .identity_cel_worker import CelPool
from .identity_contract import IdentitySource, VerifiedIdentity
from .identity_mapping import GroupConditions


_workers = ExitStack()
_lock = threading.Lock()
_pool = None


def _evaluator() -> CelPool:
    global _pool
    with _lock:
        if _pool is None:
            _pool = _workers.enter_context(CelPool())
        return _pool


@atexit.register
def close_evaluator():
    global _pool
    with _lock:
        _workers.close()
        _pool = None


def warm_evaluator():
    # Directory-only installations must remain available even without CEL.
    try:
        _evaluator()
    except CelUnavailable:
        pass


def evaluate_rules(
    rules: tuple[GroupConditions | str, ...], principal: VerifiedIdentity, source: IdentitySource, *, stored: bool = False,
) -> tuple[bool, ...]:
    if not rules:
        return ()
    batch = CelBatch.from_identity(rules, principal, source, stored=stored)
    return _evaluator().evaluate(batch)
