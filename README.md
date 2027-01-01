<p align="center">
  <img src="assets/centaeris-mark.svg" width="112" alt="Centaeris logo">
</p>

# Centaeris

English | [简体中文](README.zh-CN.md)

Ask questions across documents in your browser and open citations at the
original passage. A workspace brings together authorized models, shared
documents, skills and MCP tools for your team.

[Self-host Workspace](docs/workspace/operations/SelfHosting.md) ·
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

The installer targets Debian 13 amd64 with Docker Engine 28 or newer,
Docker Compose, cgroup v2 and `runc`. The API and chat worker
share an image. Chat needs no local command environment. Local tools use an
optional Linux host service on demand. Each document runs in a separate
container with a read-only root and no network.

[Read the self-hosting guide](docs/workspace/operations/SelfHosting.md)

## Development

| Source | Responsibility |
| --- | --- |
| [Web](packages/workspace/web/) | Browser interface |
| [API](packages/workspace/api/) | Workspace access, sessions, model policy and storage |
| [Agent worker](packages/workspace/agent-worker/) | TypeScript agent execution and tool calls |
| [Local compute](packages/workspace/local-compute/) | Optional local tool dependencies |
| [Documents](packages/workspace/documents/) | Isolated processing for retrieval and citations |
| [Installer](packages/workspace/installer/) | Host checks, installation and upgrades |

See [Building](docs/development/Building.md) for source builds,
[Testing](docs/development/Testing.md) for validation, and
[Source layout](docs/development/SourceUnification.md) for ownership.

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
