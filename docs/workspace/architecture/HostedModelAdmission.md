# Workspace model admission

The API reads the model catalog from the checkout. Administrators can
discover models through a saved provider connection. New models still
require access grants. A model being visible upstream does not authorize
a workspace user to call it.

## Request and usage

The accepted run records the user's workspace and model selection. Check
current grants, provider availability and the applicable personal and shared
token limits at dispatch. The TypeScript Worker uses the selected provider
client for Chat Completions, Responses or Messages. Provider connection
limits remain upstream.

A continuation can create a new model attempt. Keep each attempt's usage
receipt under its own identity. Preserve independently reported input,
output and total tokens. Settle a reservation when the provider supplies
the total. A missing total remains unknown. Replaying the same completed
attempt cannot create an additional receipt.

See [API model access](../reference/API.md#workspace-model-access),
[Worker configuration](../reference/Configuration.md#web-execution-ownership)
and [storage measurements](../eval/PerformanceEvaluation.md).

The [previous implementation at c306564a](https://github.com/EchoTrigger/centaeris/blob/c306564ab97a3f02417230ab156855dc10220f73/docs/workspace/architecture/HostedModelAdmission.md) describes how the older runtime routed calls.
