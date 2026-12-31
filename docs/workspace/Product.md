# Centaeris Workspace

English | [简体中文](Product.zh-CN.md)

Use the browser to ask questions, search authorized documents, inspect
citations and call tools. Workspace administrators manage model access and
membership.

Superusers install Plugins from validated ZIP files. Extension source repositories
are not included in Workspace image contexts.

## Appearance

Choose **System default**, **Dark theme**, or **Light theme** in **Settings → General → Theme**. System default is the initial choice. Manual choices persist on this device and override system changes. Replies and process headings use 14px; process details, code, and tables use 13px. Process headings and content share one gray in each theme.

## Interface language

Workspace supports English and Simplified Chinese through `react-i18next`.
The default is Simplified Chinese. Change it in **Settings → General → Language**;
the choice is saved in this browser. Sign-in pages also provide a language selector.
Changing the interface language preserves drafts and does not translate user content,
model responses, commands, or protocol identifiers.

Translation resources live in `packages/workspace/web/src/locales/`. Run
`pnpm --filter web run test:unit` for resource parity and plural checks.
The main browser regression suite explicitly selects English; dedicated language
tests cover the Chinese default, switching, and persistence.

## Install and develop

See [Installation and upgrades](operations/SelfHosting.md) and
[Building from source](../development/Building.md). The API and chat worker
handle conversations. Enable local tools separately to execute commands.
[Document processing](operations/DocumentProcessing.md) has its own image
and isolation settings.

## Contributing

Contributions are welcome. Small documentation fixes can go directly to a pull
request. For bug fixes, link a reproducible issue; discuss features, substantial
UI changes, and architecture changes with a maintainer before implementation.
Contribution commits use DCO sign-off, and pull requests pass CI and review
before merging.

See [CONTRIBUTING.md](CONTRIBUTING.md) for the contribution policy and license.

## License

Except where a file or notice says otherwise, this repository's original source
code and documentation are licensed under the
[GNU Affero General Public License v3.0 only](../../LICENSE).

The Centaeris name, logo, and official visual identity are not licensed under
the AGPL, and the software license grants no trademark rights. Third-party
materials remain under their stated licenses.
