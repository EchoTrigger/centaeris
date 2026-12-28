"""Discover complete package suites; fail closed on empty, omitted or skipped tests."""

import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import uuid


def test_cases(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from test_cases(test)
        else:
            yield test


def partition_api_suite(suite, part):
    selected = unittest.TestSuite()
    plan = {}
    for case in test_cases(suite):
        name = case.id()
        if name in plan:
            raise ValueError(f"Duplicate test identity discovered: {name}")
        # Keep a class and its fixtures together, including in mixed modules.
        owner = name.rpartition(".")[0].lower()
        plan[name] = "migrations" if "migration" in owner else "regular"
        if plan[name] == part:
            selected.addTest(case)
    digest = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
    return selected, digest


class AuditedResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.executed = Counter()
        self.audit_errors = []

    def startTest(self, test):
        self.executed[test.id()] += 1
        super().startTest(test)

    def wasSuccessful(self):
        return (super().wasSuccessful() and not self.skipped
                and not self.expectedFailures and not self.audit_errors)


class AuditedRunner(unittest.TextTestRunner):
    resultclass = AuditedResult

    def run(self, test):
        expected = Counter(case.id() for case in test_cases(test))
        result = super().run(test)
        if not expected:
            result.audit_errors.append("No tests discovered")
        if any(count != 1 for count in expected.values()):
            result.audit_errors.append("Duplicate test identities discovered")
        if expected != result.executed:
            result.audit_errors.append(
                f"Discovery/execution mismatch: missing={expected - result.executed}; "
                f"extra={result.executed - expected}"
            )
        for error in result.audit_errors:
            self.stream.writeln(f"GATE FAILED: {error}")
        self.stream.writeln(
            f"Gate: discovered={sum(expected.values())}, executed={result.testsRun}, "
            f"skipped={len(result.skipped)}, expectedFailures={len(result.expectedFailures)}, "
            f"passed={result.wasSuccessful()}"
        )
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package", choices=("api", "document_processor", "gate"))
    parser.add_argument("--api-part", choices=("regular", "migrations"))
    args = parser.parse_args()
    if args.api_part and args.package != "api":
        parser.error("--api-part requires api")
    root = Path(__file__).resolve().parents[2]
    directory = {
        "api": root / "packages/workspace/api",
        "document_processor": root / "packages/workspace/documents",
        "gate": root / "scripts/workspace",
    }[args.package]
    sys.path.insert(0, str(directory))
    if args.package != "api":
        suite = unittest.TestLoader().discover(str(directory))
        return int(not AuditedRunner(verbosity=2).run(suite).wasSuccessful())

    # Use only the explicit TEST_POSTGRES_* endpoint, never the deployed database.
    # Each invocation owns a fresh database and a temporary storage directory.
    from runtime_outbox_gate import build_test_executable

    with tempfile.TemporaryDirectory(prefix="centaeris-api-ci-") as storage:
        os.environ.update(
            DJANGO_SETTINGS_MODULE="api.test_settings",
            STORAGE_ROOT=storage,
            RUNTIME_URL="http://127.0.0.1:1",
            REDIS_URL="redis://127.0.0.1:1/15",
        )
        os.environ["CENTAERIS_TEST_RUNTIME_EXECUTABLE"] = build_test_executable(root, dict(os.environ))
        import django
        django.setup()
        from django.conf import settings
        from django.test.runner import DiscoverRunner

        settings.DATABASES["default"]["TEST"]["NAME"] = "test_centaeris_ci_" + uuid.uuid4().hex[:12]

        class ApiRunner(DiscoverRunner):
            test_runner = AuditedRunner

            def build_suite(self, *labels, **kwargs):
                suite = super().build_suite(*labels, **kwargs)
                if not args.api_part:
                    return suite
                selected, self.plan = partition_api_suite(suite, args.api_part)
                self.log(f"Selected {selected.countTestCases()} tests for {args.api_part}.")
                return selected

            def suite_result(self, suite, result, **kwargs):
                if result.wasSuccessful() and args.api_part and "GITHUB_OUTPUT" in os.environ:
                    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                        print(f"{args.api_part}={self.plan}", file=output)
                return int(not result.wasSuccessful())

        return ApiRunner(verbosity=2, interactive=False).run_tests([str(directory)])


if __name__ == "__main__":
    sys.exit(main())
