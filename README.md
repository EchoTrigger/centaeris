<p align="center">
  <img src="assets/centaeris-mark.svg" width="112" alt="Centaeris logo">
</p>

# Centaeris

English | [简体中文](README.zh-CN.md)

**A general-purpose open-source agent platform**

Centaeris helps individuals and organizations search their documents, use tools
and run skills. Ask questions across sources, follow citations to the original
passages, connect tools through MCP and run tasks in isolated environments.
The web workspace and Windows client share a Rust execution core.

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

## Self-host Workspace

Run Centaeris on your own server. Manage workspaces, connect models, upload
documents and run agent tasks in your browser. Choose who can access shared
documents.

The first deployment target is a dedicated Debian 13 amd64 server with XFS
project quotas, Docker's classic `overlay2` storage driver and gVisor.

[Read the self-hosting guide](docs/workspace/operations/SelfHosting.md)

## Windows TUI

Use the interactive terminal client in a local project or integrate Centaeris
with other tools through headless mode or stdio RPC.

[Read the Windows setup guide](docs/getting-started/Windows.md)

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
