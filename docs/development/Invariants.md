# Ownership and invariants

Use [Testing](Testing.md) to choose checks for a change. Record which
commands ran, the revision and any untested boundary.

## Workspace access

The [API](../../packages/workspace/api/) authenticates users and enforces
workspace membership, resource grants, model access and quotas. An accepted
request keeps its original identity. Check mutable grants at dispatch.
Use [admission tests](../../packages/workspace/api/app_core/test_workspace_admission_authorization.py)
and [quota tests](../../packages/workspace/api/app_core/test_quota_admission.py)
to verify denials and concurrent requests.

## Run ownership

The [TypeScript worker](../../packages/workspace/agent-worker/) runs the agent
loop. The chat service holds a [database lease](../../packages/workspace/api/app_core/workspace_run_lease.py)
while advancing the run. A previous owner cannot commit after losing that
lease. [Lease tests](../../packages/workspace/api/app_core/test_workspace_run_lease.py)
cover ownership. [Worker tests](../../packages/workspace/api/app_core/test_chat_worker.py)
cover dispatch and recovery.

## Durable facts and live delivery

Session events and model usage receipts live in PostgreSQL. Repeating a
delivery after a lost acknowledgement must preserve its identity and contents.
Keep provider-reported token counters independent. Missing usage remains
unknown. See [receipt tests](../../packages/workspace/api/app_core/test_model_usage.py)
and [storage measurements](../workspace/eval/PerformanceEvaluation.md).

Live progress may precede a completed response. Reload the durable session on
reconnect. A disconnect alone cannot establish whether a tool write happened.
Never repeat a write with an unknown outcome.

## Resource ownership

Model requests do not allocate a local command environment. A prepared
Linux host can accept tool requests through the chat worker's private socket.
Document processing has a separate image and uses `runc`. Keep Docker access
out of the chat worker. Verify the [deployment contract](../../scripts/workspace/deployment-contract.test.py)
and follow [installation and recovery](../workspace/operations/SelfHosting.md).

## Wire identities and persistent transitions

Use exact `camelCase` in public JSON and `lower_snake_case` for model tools
and parameters. Reject unknown fields. For a schema transition, test a clean
install and an upgrade from historical data, including retry after interruption.
