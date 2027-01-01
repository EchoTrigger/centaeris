"""Measure durable Workspace responses and receipts in a disposable PostgreSQL database."""
import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import uuid


def measure():
    from django.contrib.auth import get_user_model
    from django.db import connection, transaction

    from app_core.model_usage import model_attempt, record_usage
    from app_core.models import AgentRun, ModelConfig, ModelRunLog, Session, Workspace, WorkspaceMembership
    from app_core.workspace_chat import deliver_response

    user = get_user_model().objects.create_user(username="measurement")
    workspace = Workspace.objects.create(name="Observation measurement", createdBy=user)
    WorkspaceMembership.objects.create(workspace=workspace, user=user)
    run = AgentRun.objects.create(
        workspace=workspace, session=Session.objects.create(workspace=workspace, owner=user),
        user=user, modelConfig=ModelConfig.objects.create(), prompt="Synthetic prompt",
    )
    usage = {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 12}
    message = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "received"}]}
    queries = 0

    def count(execute, sql, params, many, context):
        nonlocal queries
        queries += 1
        return execute(sql, params, many, context)

    def commit(attempt):
        with transaction.atomic():
            Session.objects.select_for_update().get(pk=run.session_id)
            locked = AgentRun.objects.select_for_update().get(pk=run.pk)
            record_usage(attempt, status="success", usage=usage)
            deliver_response(
                locked, attempt.id, {"output": [message]}, "route", history_after=0, remote={},
                context_tokens=run.modelConfig.contextTokens, breakdown=None,
            )

    curve = []
    checkpoints = (20, 81, 512, 2046)
    for rounds in range(1, checkpoints[-1] + 1):
        attempt = model_attempt(run)
        with connection.execute_wrapper(count):
            commit(attempt)
        if rounds in checkpoints:
            commit(attempt)  # replay after loss of the commit acknowledgement
            point = {"rounds": rounds, "queries": queries}
            for label, rows in (("event", run.events.all()), ("receipt", ModelRunLog.objects.filter(agentRunId=run.pk))):
                # Committed tuple and JSON sizes. Exclude indexes, vacuum state, page slack and sampling queries.
                sql, params = rows.order_by().query.sql_with_params()
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT count(*), sum(pg_column_size(item)), sum(octet_length(row_to_json(item)::text)) "
                        f"FROM ({sql}) item", params,
                    )
                    total, size, serialized = cursor.fetchone()
                if total != rounds:
                    raise AssertionError(f"{label} rows after replay: {total}, expected {rounds}")
                point[label + "Rows"] = total
                point[label + "Bytes"] = size
                point[label + "JsonBytes"] = serialized
            print(json.dumps(point), flush=True)
            curve.append(point)
    return curve


def benchmark():
    import django
    from django.conf import settings
    from django.test.runner import DiscoverRunner

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packages/workspace/api"))
    os.environ["DJANGO_SETTINGS_MODULE"] = "api.test_settings"
    django.setup()
    db = settings.DATABASES["default"]
    if (os.getenv("CENTAERIS_ALLOW_POSTGRES_TEST_RESET") != "1" or db["HOST"] not in ("127.0.0.1", "localhost")
            or db["ENGINE"] != "django.db.backends.postgresql"):
        raise SystemExit("Explicit disposable loopback PostgreSQL test database required")
    db["TEST"]["NAME"] = "test_centaeris_perf_" + uuid.uuid4().hex
    runner = DiscoverRunner(interactive=False)
    previous = runner.setup_databases()
    try:
        return measure()
    finally:
        runner.teardown_databases(previous)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="workspace-perf-") as tmp:
        tempfile.tempdir = tmp
        curve = benchmark()
    args.output.write_text(json.dumps({"source": "workspace-postgresql", "curve": curve}, indent=2) + "\n")
    baseline = curve[1]
    for sample in curve[2:]:
        for metric in ("queries", "eventBytes", "receiptBytes", "eventJsonBytes", "receiptJsonBytes"):
            if not 0 < sample[metric] / sample["rounds"] < 1.15 * baseline[metric] / baseline["rounds"]:
                raise AssertionError(f"{metric} per round grew by at least 15% at {sample['rounds']} rounds")


if __name__ == "__main__":
    main()
