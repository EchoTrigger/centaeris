import errno
import math
import os
import signal
import sys
import time
from dataclasses import replace
from unittest import TestCase, skipUnless
from unittest.mock import patch

from pebble import ProcessExpired

from . import identity_cel_worker as worker
from .identity_cel_contract import CelBatch, CelInvalid, CelUnavailable


def _sample(user="00000001"):
    return CelBatch(
        rules=('size(attributes["user"]) <= 8',), allowed=frozenset({"user"}),
        attributes=(("user", user),), revision="source-v1",
    )


def _limits():
    import mmap
    import resource

    try:
        with mmap.mmap(-1, 513 * 1024 * 1024):
            error = None
    except OSError as exc:
        error = exc.errno
    return (
        resource.getrlimit(resource.RLIMIT_CORE), resource.getrlimit(resource.RLIMIT_AS),
        error, "CEL_PRIVATE_MARKER" in os.environ,
        signal.getitimer(signal.ITIMER_PROF), signal.getitimer(signal.ITIMER_REAL),
    )


def _overrun(cpu):
    from . import identity_cel

    # Finite workloads even if a timer is broken. Allow for a busy runner.
    def work(batch):
        if cpu:
            end = time.process_time() + 0.2
            while time.process_time() < end:
                pass
        else:
            time.sleep(0.5)

    with (
        patch.object(identity_cel, "evaluate_batch", work),
        patch.object(worker, "_CPU_SECONDS", 0.02 if cpu else 1),
        patch.object(worker, "_WALL_SECONDS", 3 if cpu else 0.04),
    ):
        worker._execute(_sample(), time.monotonic() + 4)


class CelPoolContractTests(TestCase):
    def test_invalid_capacities_and_unsupported_platform_do_not_start_a_pool(self):
        for kwargs in ({"workers": 0}, {"workers": True}, {"queue_size": -1}, {"queue_size": False}):
            with self.assertRaises(ValueError):
                worker.CelPool(**kwargs)
        with patch.object(sys, "platform", "unsupported"):
            with self.assertRaises(CelUnavailable), worker.CelPool():
                self.fail("unsupported platform accepted an unguarded pool")


@skipUnless(sys.platform == "linux", "requires Linux address-space and interval timers")
class CelPoolTests(TestCase):
    def test_pool_lifetime_and_invalid_submissions(self):
        pool = worker.CelPool(workers=2)
        with self.assertRaises(CelUnavailable):
            pool.evaluate(_sample())
        with pool:
            with self.assertRaises(CelInvalid):
                pool.evaluate("private-marker")
            for timeout in (0, -1, True, None, math.nan, math.inf):
                with self.assertRaises(CelUnavailable):
                    pool.evaluate(_sample(), timeout=timeout)
            self.assertEqual(pool.evaluate(_sample()), (True,))
            self.assertEqual(pool.evaluate(_sample("000000001")), (False,))
        with self.assertRaises(CelUnavailable):
            pool.evaluate(_sample())

    def test_checked_projection_has_no_facts_and_is_cached_per_expression_policy_and_source(self):
        query = replace(_sample(), attributes=(), allowed=frozenset({"user", "other"}))
        with worker.CelPool() as pool, patch.object(pool._pool, "schedule", wraps=pool._pool.schedule) as submit:
            for invalid in (_sample(), replace(query, invalid=frozenset({"other"})), replace(query, rules=(b"{}",))):
                with self.assertRaises(CelInvalid):
                    pool.referenced_fields(invalid)
            submit.assert_not_called()
            self.assertEqual(pool.referenced_fields(query), {"user"})
            self.assertEqual(pool.referenced_fields(query), {"user"})
            self.assertEqual(submit.call_count, 1)
            self.assertEqual(pool.referenced_fields(replace(query, revision="source-v2")), {"user"})
            self.assertEqual(submit.call_count, 2)
            other = 'attributes["other"].startsWith("a")'
            self.assertEqual(pool.referenced_fields(replace(query, rules=(*query.rules, other))), {"user", "other"})
            self.assertEqual(submit.call_count, 3)
            with self.assertRaises(CelInvalid):
                pool.referenced_fields(replace(query, allowed=frozenset({"other"})))
            with self.assertRaises(CelInvalid):
                pool.referenced_fields(replace(query, rules=('attributes[attributes["user"]] == "a"',)))
            self.assertEqual(pool.referenced_fields(query), {"user"})

    def test_memory_rejection_clean_environment_and_timer_reset(self):
        with patch.dict(os.environ, CEL_PRIVATE_MARKER="synthetic"), worker.CelPool() as pool:
            self.assertEqual(pool.evaluate(_sample()), (True,))
            core, address, error, inherited, cpu, wall = pool._pool.schedule(_limits).result(timeout=5)
            self.assertEqual(core, (0, 0))
            self.assertGreater(address[0], 0)
            self.assertLessEqual(address[0], 512 * 1024 * 1024)
            self.assertEqual(address[0], address[1])
            self.assertEqual(error, errno.ENOMEM)
            self.assertFalse(inherited)
            self.assertEqual((cpu, wall), ((0, 0), (0, 0)))
            self.assertEqual(pool.evaluate(_sample()), (True,))

    def test_cpu_and_wall_time_terminate_only_the_offending_worker(self):
        with worker.CelPool() as pool:
            for cpu, expected in ((True, signal.SIGPROF), (False, signal.SIGALRM)):
                with self.subTest(cpu=cpu):
                    with self.assertRaises(ProcessExpired) as expired:
                        pool._pool.schedule(_overrun, args=(cpu,), timeout=5).result(timeout=6)
                    self.assertEqual(expired.exception.exitcode, -expected)
                    self.assertEqual(pool.evaluate(_sample(), timeout=5), (True,))
                    self.assertNotEqual(pool._pool.schedule(os.getpid).result(timeout=5), expired.exception.pid)

    def test_rejected_batch_exposes_no_expression_or_fact(self):
        invalid = CelBatch(
            rules=('size(attributes["user"]) <= 8', 'private_expression('),
            attributes=(("user", "private_fact"),), allowed=frozenset({"user"}), revision="source-v1",
        )
        with worker.CelPool() as pool:
            with self.assertRaises(CelInvalid) as error:
                pool.evaluate(invalid)
            self.assertEqual(str(error.exception), "identity_group_expression_invalid")
            self.assertEqual(pool.evaluate(_sample()), (True,))

    def test_expired_request_keeps_capacity_until_worker_finishes(self):
        from concurrent.futures import Future

        for queue_size in (0, 1):
            with self.subTest(queue_size=queue_size), worker.CelPool(queue_size=queue_size) as pool:
                # A transport that has accepted one batch but has not yet acknowledged its exit.
                pending = Future()
                with patch.object(pool._pool, "schedule", return_value=pending) as submit:
                    with self.assertRaises(CelUnavailable):
                        pool.evaluate(_sample(), timeout=0.02)
                    with self.assertRaises(CelUnavailable):
                        pool.evaluate(_sample(), timeout=0.02)
                    self.assertEqual(submit.call_count, 1)
                    pending.set_result((True,))
                self.assertEqual(pool.evaluate(_sample("000000001")), (False,))
