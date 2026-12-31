# Windows TUI setup

> Historical reference for [revision c306564a](https://github.com/EchoTrigger/centaeris/blob/c306564ab97a3f02417230ab156855dc10220f73/docs/getting-started/Windows.md).
> For current setup and contracts, use the [Workspace documentation](../README.md).

The standalone client runs on Windows x64 (AMD64). Install Git for Windows
so the Runtime can run local commands through Git Bash. To use the client
before the Preview is published, [build from source](#build-from-source).

## Install a published Preview

The planned first GitHub pre-release has the exact tag `tui-v0.1.0`. Check
the [release process](../development/ReleaseProcess.md) and confirm that
the official release for that tag includes `centaeris-windows-x64.zip`
and `centaeris-source.zip` before using these instructions.

Once published, use the installer from the matching source checkout:

```powershell
.\scripts\install-tui.ps1 -Release tui-v0.1.0
```

The default `latest` selects stable TUI releases only. For a manual install,
extract `centaeris-windows-x64.zip` and run the following from its directory:

```powershell
.\cet.exe --workspace C:\path\to\project
```

The archive includes the Runtime and System Skills. You can run it without
the build toolchain. The default user data root is
`%USERPROFILE%\.centaeris`. Multiple CLI windows can share this directory
with one writer per session. The raw `rpc` mode needs exclusive access to
the data directory.

## Build from source

### Requirements

- Rust `1.95.0` (pinned by `rust-toolchain.toml`)
- Node.js `22.21.0`
- pnpm `12.10.1`
- Git for source development
- Git for Windows (provides the verified `bash.exe` used for host execution); see
  [local execution](../architecture/LocalExecution.md)

Clone the repository and install locked dependencies:

```powershell
npm install --global pnpm@12.10.1
pnpm install --frozen-lockfile
cargo fetch --locked
```

### TUI source build

Build the standalone TUI archive:

```powershell
.\scripts\build-tui.ps1
```

The archive is written to
`packages/cli/dist/centaeris-windows-x64.zip`. It contains `cet.exe`,
license material, and a file manifest
verified by the installer.

## First run

Choose a working directory and configure a model with `/model`. To select the directory,
pass `--workspace C:\path\to\project`. Local data is created in the user's data
root. A missing or unverified Git Bash or corrupt local
state fails explicitly.

## Verify native execution

From a clean Windows x64 checkout, use the pinned Rust toolchain and verified
[Git for Windows Bash](../architecture/LocalExecution.md#windows). Run:

```powershell
cargo test --locked -p centaeris-tui --test local_execution_sandbox native_windows_executes_commands_through_git_bash -- --exact
```

Cargo builds `cet` and the test uses that binary with a temporary workspace. It
requires a successful Bash exit, a file written by Bash, and a file written
through the host filesystem operation. The test removes its workspace on
success. If it fails, inspect the reported error and only the temporary test
workspace it created. This check uses no model credentials or user profile.

See [product acceptance paths](../development/Acceptance.md)
for Runtime persistence and hosted checks.
