# Provider catalog

`packages/model-catalog/centaeris_model_catalog/catalog.json` owns built-in
provider routes, model identities, context limits, and reasoning modes. The
model-catalog crate validates this data and embeds the shared provider logos.
Logo licenses and attribution live beside the assets.

Desktop displays providers by catalog tier and obtains models from Runtime.
Credentials determine availability. Each model's selected reasoning mode is
persisted independently. Saved selections and preferences are read as stored;
model availability and supported modes are checked when selected or used.

The Rust model gateway owns provider request and response semantics. Anthropic
continuations preserve content blocks and thinking signatures. Gemini's
OpenAI-compatible adapter preserves opaque tool-call thought signatures.
Provider-specific cache parameters are emitted only for supported endpoints.

The CLI and Workspace Runtime embed the same catalog. Workspace imports chat
models when an administrator connects a provider template. Updating the catalog
does not change model revisions or credentials in an existing workspace.

Catalog data changes use catalog validation and directly affected checks.
Adapter changes also run their focused protocol tests. Tests cover model identity
uniqueness, route and reasoning-mode validation, tool continuation, and persistent
per-model preferences. Live provider acceptance uses separately configured
credentials and is not implied by unit tests.

## Chat models

Kimi Code uses `k3.1-pro`, `k3.1-pro-highspeed`, `kimi-for-coding`
(K2.8 Preview), and `kimi-for-coding-highspeed` (K2.7 Code). The first three
expose `low`, `high`, and `max` reasoning effort. The high-speed K2.7 model has
thinking enabled without an effort selector. See the
[Kimi Code model configuration](https://www.kimi.com/code/docs/kimi-code/models.html).

Provider routes retain their own model IDs. OpenCode Go and Command Code GOAT
include DeepSeek V4.1 Flash, DeepSeek V4 Pro, and GLM-5.3 Flash. Their model IDs
and endpoints come from the [OpenCode Go](https://opencode.ai/docs/go/) and
[Command Code](https://commandcode.ai/docs/reference/cli/models) references.

Catalog output limits configure ordinary request budgets. Kimi K3.1 retains its
documented 131,072-token default. Gemini 4 Carbon, Neon, and Hydrogen use the
65,536-token synchronous limit. Extended-output services use separate provider
contracts.

## Decision models

The catalog lists Jev routes in `decisionModels`. The local typed-model process
sends `state` and `questions` to the selected System One endpoint. Workspace
keeps these routes out of chat templates and model pickers.

For a built-in route, set `CENTAERIS_TYPED_MODEL_PROVIDER` and
`CENTAERIS_TYPED_MODEL_MODEL` to the values in one row. Supply the key in the
variable in the last column. Leave `CENTAERIS_TYPED_MODEL_URL` and
`CENTAERIS_TYPED_MODEL_KEY` unset.

| Provider ID | Model ID | Key variable |
|---|---|---|
| [TypeSafe](https://docs.typesafe.ai/models) `typesafe.default` | `jev-1.14.0` | `TYPESAFE_API_KEY` |
| [Command Code](https://commandcode.ai/docs/provider) `command-code-goat.default` | `typesafe/jev-1.14.0` | `COMMAND_CODE_API_KEY` |
| [OpenCode Go](https://opencode.ai/docs/console/go/) `opencode-go.default` | `jev-1.14` | `OPENCODE_API_KEY` |

For a custom endpoint, leave the provider unset. Set `CENTAERIS_TYPED_MODEL_URL`
to the complete URL, set `CENTAERIS_TYPED_MODEL_MODEL` to the exact model ID,
and supply `CENTAERIS_TYPED_MODEL_KEY` if the endpoint requires authentication.
