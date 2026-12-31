"""A bounded, explicitly owned process pool for identity condition batches."""
import multiprocessing
import os
import signal
import sys
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import replace

from pebble import ProcessPool

from .identity_cel_contract import CelBatch, CelInvalid, CelUnavailable


_ADDRESS_SPACE = 512 * 1024 * 1024
_CPU_SECONDS = 0.25
_WALL_SECONDS = 0.5
_UNAVAILABLE = "identity_group_evaluator_unavailable"
_INVALID = "identity_group_expression_invalid"


def _initialize(ready):
    import resource

    os.environ.clear()
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    limits = resource.getrlimit(resource.RLIMIT_AS)
    limit = min(value for value in (*limits, _ADDRESS_SPACE) if value != resource.RLIM_INFINITY)
    resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    for sig in (signal.SIGALRM, signal.SIGPROF):
        signal.signal(sig, signal.SIG_DFL)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGALRM, signal.SIGPROF})

    # Every replacement must pass the same check before it accepts a batch.
    probe = CelBatch(
        rules=('size(attributes["user"]) <= 8',), allowed=frozenset({"user"}),
        attributes=(("user", "sample"),), revision="warmup",
    )
    if _execute(probe, time.monotonic() + 10) != (True,):
        raise CelUnavailable(_UNAVAILABLE)
    ready.release()


@contextmanager
def _budget(deadline):
    # RLIMIT_CPU counts the worker's lifetime. Reset both timers for each batch.
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise CelUnavailable(_UNAVAILABLE)
    try:
        signal.setitimer(signal.ITIMER_REAL, min(remaining, _WALL_SECONDS))
        signal.setitimer(signal.ITIMER_PROF, _CPU_SECONDS)
        yield
    finally:
        signal.setitimer(signal.ITIMER_PROF, 0)
        signal.setitimer(signal.ITIMER_REAL, 0)


def _execute(batch, deadline, fields_only=False):
    # Import the native runtime only in the child, after applying the limits.
    from .identity_cel import evaluate_batch, referenced_fields

    try:
        with _budget(deadline):
            return referenced_fields(batch) if fields_only else evaluate_batch(batch)
    except CelInvalid:
        raise CelInvalid(_INVALID) from None
    except Exception:
        raise CelUnavailable(_UNAVAILABLE) from None


class CelPool:
    """One owner opens and closes the pool. Concurrent callers only submit data."""

    def __init__(self, workers: int = 1, *, queue_size: int = 4, startup_timeout: float = 10):
        if type(workers) is not int or workers < 1 or type(queue_size) is not int or queue_size < 0:
            raise ValueError("invalid_cel_pool_capacity")
        if type(startup_timeout) not in (int, float) or not 0 < startup_timeout <= threading.TIMEOUT_MAX:
            raise CelUnavailable(_UNAVAILABLE)
        self._startup_timeout = startup_timeout
        self._fields = OrderedDict()
        self._fields_lock = threading.Lock()
        self._workers = workers
        self._slots = threading.BoundedSemaphore(workers)
        self._waiting = threading.BoundedSemaphore(queue_size)
        self._pool = None

    def __enter__(self):
        if sys.platform != "linux" or self._pool is not None:
            raise CelUnavailable(_UNAVAILABLE)
        pool = None
        try:
            deadline = time.monotonic() + self._startup_timeout
            context = multiprocessing.get_context("spawn")
            ready = context.Semaphore(0)
            pool = ProcessPool(
                max_workers=self._workers, context=context, initializer=_initialize, initargs=(ready,),
            )
            if not pool.active or not all(
                ready.acquire(timeout=deadline - time.monotonic()) for _ in range(self._workers)
            ):
                raise CelUnavailable(_UNAVAILABLE)
        except Exception:
            if pool is not None:
                pool.stop()
                pool.join()
            raise CelUnavailable(_UNAVAILABLE) from None
        self._pool = pool
        return self

    def __exit__(self, *_):
        pool, self._pool = self._pool, None
        pool.close()
        try:
            pool.join(timeout=2)
        except TimeoutError:
            pool.stop()
            pool.join()

    def _reserve(self, deadline):
        # Hold waiting callers here, outside Pebble's unbounded submission queue.
        if self._slots.acquire(blocking=False):
            return
        if not self._waiting.acquire(blocking=False):
            raise CelUnavailable(_UNAVAILABLE)
        try:
            if not self._slots.acquire(timeout=deadline - time.monotonic()):
                raise CelUnavailable(_UNAVAILABLE)
        finally:
            self._waiting.release()

    def _submission(self, batch, timeout):
        if type(batch) is not CelBatch:
            raise CelInvalid(_INVALID)
        pool = self._pool
        if pool is None or type(timeout) not in (int, float) or not 0 < timeout <= threading.TIMEOUT_MAX:
            raise CelUnavailable(_UNAVAILABLE)
        return pool, time.monotonic() + timeout

    def referenced_fields(self, batch: CelBatch, *, timeout: float = 1.0) -> frozenset[str]:
        pool, deadline = self._submission(batch, timeout)
        if batch.attributes or batch.invalid or any(type(rule) is not str for rule in batch.rules):
            raise CelInvalid(_INVALID)
        # Cache projections, never programs or observations. No lock spans a worker call.
        fields, missing = set(), []
        with self._fields_lock:
            for source in batch.rules:
                key = (source, batch.allowed, batch.revision)
                if key in self._fields:
                    fields.update(self._fields[key])
                    self._fields.move_to_end(key)
                else:
                    missing.append(source)
        if missing:
            request = replace(batch, rules=tuple(missing))
            projections = []
            for part in request.parts():
                projections.extend(self._submit(pool, part, deadline, fields_only=True))
            with self._fields_lock:
                for source, projection in zip(missing, projections, strict=True):
                    fields.update(projection)
                    self._fields[source, batch.allowed, batch.revision] = projection
                    if len(self._fields) > 2048:
                        self._fields.popitem(last=False)
        return frozenset(fields)

    def evaluate(self, batch: CelBatch, *, timeout: float = 1.0) -> tuple[bool, ...]:
        pool, deadline = self._submission(batch, timeout)
        results = []
        for part in batch.parts():
            results.extend(self._submit(pool, part, deadline))
        return tuple(results)

    def _submit(self, pool, batch, deadline, *, fields_only=False):
        self._reserve(deadline)
        try:
            if pool is not self._pool or time.monotonic() >= deadline:
                raise CelUnavailable(_UNAVAILABLE)
            future = pool.schedule(_execute, args=(batch, deadline, fields_only), timeout=1)
        except Exception:
            self._slots.release()
            raise CelUnavailable(_UNAVAILABLE) from None

        # Cancelling a Pebble future releases its callbacks before the worker exits.
        # Keep the slot until completion. The child's deadline cancels expired work.
        future.add_done_callback(lambda _: self._slots.release())
        try:
            result = future.result(timeout=deadline - time.monotonic())
        except CelInvalid:
            raise CelInvalid(_INVALID) from None
        except Exception:
            raise CelUnavailable(_UNAVAILABLE) from None
        if time.monotonic() >= deadline or type(result) is not tuple or len(result) != len(batch.rules):
            raise CelUnavailable(_UNAVAILABLE)
        if fields_only:
            if not all(type(fields) is frozenset and fields and fields <= batch.allowed for fields in result):
                raise CelUnavailable(_UNAVAILABLE)
        elif not all(type(value) is bool for value in result):
            raise CelUnavailable(_UNAVAILABLE)
        return result
