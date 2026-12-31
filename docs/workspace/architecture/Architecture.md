# Workspace architecture

## Ownership

The browser communicates with the Workspace API. The API owns user and
group grants, sessions, run leases, tool authorization and usage receipts.
The chat service starts a persistent Node process from the API image. Its
[TypeScript worker](../../../packages/workspace/agent-worker/) runs the
OpenAI Agents SDK and calls provider clients. Local tools and document
processing use separate isolation mechanisms.

## Request flow

1. The Web client sends an authenticated request to the API. The API checks
   membership, session ownership, model access and accepted input files. It
   stores the request and authorization before returning the run identity.
2. The [chat supervisor](../../../packages/workspace/api/app_core/management/commands/run_chat_worker.py)
   claims the run. Its lease limits who can commit events. It starts
   additional work while waiting for provider replies.
3. The Worker obtains the authorized route and calls the model. Tools use
   current permissions. A denial or failure returns to the agent, which
   can continue the conversation.
4. The API records model usage and response events. The browser uses live
   updates while a turn is running and durable events after reconnect.
   Subsequent turns use the sealed conversation.

## Run lifecycle dispatch

PostgreSQL holds the original run identity, ownership and durable progress.
A worker must hold a current lease to publish. After interruption, recover
from committed model responses and tool results. If a write has an unknown
outcome, check its original operation before proceeding. Do not issue a
second write. Cancellation ends publication rights. Late provider usage can
still settle against the original attempt.

## Deployment trust boundary

| Operation | Execution boundary |
| --- | --- |
| Chat, title generation and model discovery | API image with Node SDK clients |
| Local command | On-demand private workspace on a prepared Linux host |
| Document conversion and OCR | Separate `runc` container without network access |
| Uploads and generated files | Authorized file metadata and versioned object storage |

The chat worker has no Docker socket. Only an explicitly enabled local
overlay mounts the host service socket. Document workers use the local
Docker daemon to launch the registered processor image. A host with only
chat and document processing can leave the local tool service disabled.

See [configuration](../reference/Configuration.md), [data recovery](../operations/Data.md),
[model admission](HostedModelAdmission.md), [document processing](../operations/DocumentProcessing.md)
and [operator checks](../operations/SelfHosting.md).

The [previous implementation at c306564a](https://github.com/EchoTrigger/centaeris/blob/c306564ab97a3f02417230ab156855dc10220f73/docs/workspace/architecture/Architecture.md) documents the retired runtime and its storage contracts.
