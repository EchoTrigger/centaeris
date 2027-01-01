"""Log in to the isolated workspace and wait for one mock-backed run."""

import json
import os
import subprocess
import sys
import uuid

if __package__:
    from .pool_workload import Client, setup_model
else:
    from pool_workload import Client, setup_model


API = os.environ.get("API_BASE", "http://localhost:18000")
EMAIL = os.environ.get("PERF_ADMIN_EMAIL", "perf-admin@localhost.invalid")
PASSWORD = os.environ.get("PERF_ADMIN_PASSWORD")


def read_terminal(stream):
    for raw in stream:
        line = raw.decode("utf-8").strip()
        if not line.startswith("data:"):
            continue
        item = json.loads(line[5:].strip())
        event_type = (item.get("event") or item).get("type")
        if event_type in {"agent_run_completed", "agent_run_failed", "agent_run_interrupted"}:
            return event_type
    raise RuntimeError("Event stream ended without a terminal event")


def run_bounded_smoke():
    # A process deadline also bounds a continuously active nonterminal stream.
    return subprocess.run([sys.executable, __file__, "--smoke-child"], timeout=180).returncode


def main():
    if not PASSWORD:
        print("需要 PERF_ADMIN_PASSWORD（与 .env 的 BOOTSTRAP_SUPERADMIN_PASSWORD 一致）")
        sys.exit(1)

    client = Client([], api_base=API)
    workspace_id, model_id = setup_model(client, EMAIL, PASSWORD, "perf-instant")
    print(f"     workspace: {workspace_id}")
    body = client.call("POST", f"/api/workspaces/{workspace_id}/sessions/new/messages", {
        "operationId": uuid.uuid4().hex,
        "text": "Run the perf smoke: call your tool once, then finish.",
        "attachmentRefs": [],
        "modelConfigRef": model_id,
    }, expected=(202,))
    session_id = body["sessionId"]
    agent_run_id = body["agentRunId"]
    print(f"     session: {session_id}  run: {agent_run_id}")

    request = client.request("GET", f"/api/sessions/{session_id}/agent-runs/{agent_run_id}/events")
    request.add_header("Accept", "text/event-stream")
    with client.opener.open(request, timeout=60) as stream:
        terminal = read_terminal(stream)

    if terminal == "agent_run_completed":
        print(f"终态到达: {terminal}")
        return
    print(f"FAIL: 终态异常: {terminal}")
    sys.exit(1)


if __name__ == "__main__":
    if sys.argv[1:] == ["--smoke-child"]:
        main()
    else:
        try:
            sys.exit(run_bounded_smoke())
        except subprocess.TimeoutExpired:
            print("FAIL: smoke exceeded its 180-second deadline")
            sys.exit(1)
