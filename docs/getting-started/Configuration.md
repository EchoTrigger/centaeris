# Local configuration

> Historical reference for [revision c306564a](https://github.com/EchoTrigger/centaeris/blob/c306564ab97a3f02417230ab156855dc10220f73/docs/getting-started/Configuration.md).
> For current setup and contracts, use the [Workspace documentation](../README.md).

## User data

The Local Runtime resolves its data root from `CENTAERIS_DESKTOP_DATA_DIR` when
explicitly set; otherwise it uses `%USERPROFILE%\.centaeris` on Windows or
`$HOME/.centaeris` elsewhere.

The root contains configuration, Session files, Runtime state, encrypted or
protected credential material, managed Plugins, and installed System Skills.
Back up or remove it only as an intentional user-data operation. Uninstalling a
binary does not imply deleting this directory.

## Working directory

Each Session uses an explicitly activated working directory. Desktop can use a
selected directory or create a dated directory below the user's home for its
default-directory option. TUI starts from the current directory unless the
user selects another workspace.

Core treats execution paths as Host-owned identities. It does not copy the
working tree into a managed snapshot.

## Models and credentials

Model configuration is managed through the client and Local Runtime. Secrets
must not be placed in a Plugin manifest, Skill, Session, or source repository.
A missing or invalid credential prevents the affected model from running.

## Agent prompt

Set `CENTAERIS_AGENT_PROMPT` before starting `cet` to replace the default Agent
Prompt for TUI, headless, and RPC sessions. Leave it empty for the built-in
prompt. The value applies to local subagents as well. The Runtime normalizes
line endings and Unicode, trims outer whitespace, and accepts up to 16,000
Unicode characters.

Core assembles the prompt with the fixed Harness, Host Instructions supplied
through `CENTAERIS_HOST_PROMPT`, and the current Session's runtime context. The
`single_response` process profile ignores `CENTAERIS_AGENT_PROMPT`.

## Single-response process profile

When `CENTAERIS_PROCESS_PROFILE=single_response`, the generation deadline
defaults to 10 seconds. Set `CENTAERIS_SINGLE_RESPONSE_TIMEOUT_MS` to a positive
integer in milliseconds to change the deadline and the model HTTP request
timeout. For example, `15000` sets a 15-second limit.

## Plugins

Managed Plugins live below the user data root. The executable may also contain
a read-only bundled Plugin directory. Duplicate package identities across roots
fail; search order never silently overrides a package.

Enabling, disabling, installing, updating, or uninstalling a Plugin affects a
later resolved activation. A running AgentRun keeps the activation it started
with.

## System Skills

Desktop and TUI distributions include the three public System Skills from
`system-skills/` in this source tree: `runtime-recovery`, `skill-creator`, and
`skill-installer`. Builds validate the bundle and preserve its upstream
LICENSE/NOTICE files. A standalone development Runtime can use
`CENTAERIS_SYSTEM_SKILLS_SOURCE` to point at this directory; release builds
always package the checked-in source.
