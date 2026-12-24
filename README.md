<p align="center">
  <img src="assets/centaeris-mark.svg" width="112" alt="Centaeris logo">
</p>

# Centaeris

English | [简体中文](README.zh-CN.md)

Centaeris is an open-source agent platform for individuals and teams. Search across
your documents, follow citations to the exact passages, and run skills in isolated
Workspace environments. Connect your tools through MCP. The web workspace and
Windows client share a Rust execution core.

[Self-host Workspace](docs/workspace/operations/SelfHosting.md) ·
[Windows TUI](docs/getting-started/Windows.md) ·
[Docs](docs/README.md) ·
[Architecture](docs/workspace/architecture/Architecture.md) ·
[License](LICENSE) ·
[Issues](https://github.com/EchoTrigger/centaeris/issues)

![The web workspace answers a campus design question using two documents. The selected passage is highlighted beside the answer.](assets/workspace-citations.png)

[Watch the 10-second demo](assets/workspace-demo.mp4) ·
[View the first-run screen](assets/workspace-install.png)

The screenshot and silent recording show the Web UI with sample data. The demo
opens each citation in turn to compare the answer with the site survey and
planting guide. It uses simulated API responses.

## Choose a product

### Hosted Workspace

Run the web app on a server you control. Give team members access to shared
materials, configure a model in the browser, and check answers against the
original documents.

[Check the host requirements](docs/workspace/operations/SelfHosting.md) before
preparing a machine. Debian 13 on amd64 is the first target awaiting full
release testing. Workspace requires XFS project quotas, classic Docker
`overlay2`, gVisor and native host components. The guide covers the installation
token, administrator setup and first sign-in. No verified public installer is
available yet.

### Windows TUI

Work in a local project with the interactive terminal client, or run it headless
or through stdio RPC. The [Windows x64 guide](docs/getting-started/Windows.md)
covers Git Bash, source builds and model selection. The planned
`tui-v0.1.0` Preview has its own [release process](docs/development/ReleaseProcess.md).
A download link will follow public release and verification.

## Development

### Repository layout

| Package | Responsibility |
| --- | --- |
| [`packages/core`](packages/core/README.md) | Runtime semantics and contracts |
| [`packages/agent`](packages/agent/README.md) | Rust Agent SDK and local execution adapters |
| [`packages/sdk`](packages/sdk/README.md) | Typed TypeScript Session client |
| [`packages/cli/runtime`](packages/cli/runtime/README.md) | In-process local Runtime |
| [`packages/sqlite`](packages/sqlite/README.md) | SQLite RuntimeStore adapter |
| [`packages/mcp`](packages/mcp/README.md) | MCP adapter |
| [`packages/model-catalog`](packages/model-catalog/README.md) | Rust model catalog |
| [`packages/model-http`](packages/model-http/Cargo.toml) | Shared model HTTP and streaming transport |
| [`packages/electron-shell`](packages/electron-shell/README.md) | Dormant Electron infrastructure |
| [`packages/cli`](packages/cli/README.md) | Interactive, Print, JSON and RPC entry points |
| [`packages/ui`](packages/ui/README.md) | Shared frontend foundations |
| [`packages/visuals`](packages/visuals/package.json) | Shared visualization rendering |
| [`packages/workspace/api`](packages/workspace/api/README.md) | Hosted control plane |
| [`packages/workspace/runtime`](packages/workspace/runtime/README.md) | Hosted Runtime adapter |
| [`packages/workspace/executor`](packages/workspace/executor/README.md) | Hosted execution agent and sandbox tools |
| [`packages/workspace/web`](packages/workspace/web/README.md) | Hosted Web interface |
| [`packages/workspace/documents`](packages/workspace/documents/README.md) | Material processing service |

`system-skills/` holds local-product built-in System Skills; `skills/system/`
holds hosted-product built-in System Skills. Neither is a workspace package.

See [source and product boundaries](docs/development/SourceUnification.md) and
[hosted product documentation](docs/workspace/README.md). Root dependency files
and Compose entries serve independently selectable products.

### Build from source

Requirements: the Rust toolchain in `rust-toolchain.toml`, Node.js 22.21.0,
pnpm 12.10.1 and Python 3.12.

```sh
python3 scripts/ci.py Source
```

Use `python` on Windows. See [portable source development](docs/development/Building.md)
for the common gates and [Windows setup](docs/getting-started/Windows.md) for the complete build and
first-run paths. The runtime and tests do not require an installed Plugin. The
TUI distribution includes the public System Skills in this tree;
other extensions are separate versioned assets.

## Documentation

Start with [the documentation index](docs/README.md). It separates user setup,
runtime concepts, public contracts, development, and release verification.

## Contributing

Contributions are welcome. Small documentation fixes can go directly to a pull
request. For bug fixes, link a reproducible issue; discuss features, substantial
UI changes, and architecture changes with a maintainer before implementation.
Contribution commits use DCO sign-off, and pull requests pass CI and review
before merging.

See [CONTRIBUTING.md](CONTRIBUTING.md) for the contribution policy and license.

## License

Copyright (C) 2026 EchoTrigger. See [COPYRIGHT](COPYRIGHT) for the ownership
notice.

Except where a file or notice says otherwise, the original source code and
documentation in this repository are licensed under the
[GNU Affero General Public License v3.0 only](LICENSE).

All first-party packages use the same license. See [LICENSING.md](LICENSING.md)
for package coverage and third-party notices.

The Centaeris name, logo, and official visual identity are not licensed under
the AGPL, and the software license grants no trademark rights. Third-party
materials remain under their stated licenses.

Bundled font licenses are indexed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
