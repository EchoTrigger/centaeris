<p align="center">
  <img src="assets/centaeris-mark.svg" width="112" alt="Centaeris 标志">
</p>

# Centaeris

[English](README.md) | 简体中文

Centaeris 是面向个人与团队的通用开源智能体平台。你可以从多份资料中查找答案，点击引用核对原文，通过 MCP 接入工具，并在 Workspace 的隔离环境中执行技能。Web 工作台和 Windows 本地客户端共用 Rust 执行核心。

[Workspace 自托管](docs/workspace/operations/SelfHosting.md) · [Windows TUI](docs/getting-started/Windows.md) · [文档](docs/README.md) · [架构](docs/workspace/architecture/Architecture.md) · [许可证](LICENSE) · [问题与建议](https://github.com/EchoTrigger/centaeris/issues)

![Web 工作台综合两份资料回答校园雨水花园选址与植物搭配问题，右侧高亮显示选中引用的原文。](assets/workspace-citations.png)

[观看 10 秒演示](assets/workspace-demo.mp4) · [查看首次安装界面](assets/workspace-install.png)

截图与静音演示来自真实 Web 界面，使用合成数据和模拟 API 响应。演示依次打开两条引用，对照校园雨洪调研和植物配置手册中的原文。

## 选择产品

### Hosted Workspace

在自己的服务器上运行 Web 工作台，为团队分配共享资料的访问权限。管理员在浏览器中配置模型，成员可在回答旁直接核对原文。

准备服务器前请先[检查宿主要求](docs/workspace/operations/SelfHosting.md)。首个计划验收的平台是 Debian 13 amd64，仍待完成发行物端到端验证。宿主需要 XFS 项目配额、Docker 经典 `overlay2`、gVisor 和原生执行组件。指南说明如何使用安装令牌、创建管理员和首次登录。目前尚无通过验收的公开安装包。

### Windows TUI

在本地项目目录中使用交互终端，也可以通过无头模式或 stdio RPC 调用客户端。[Windows x64 指南](docs/getting-started/Windows.md)介绍 Git Bash、源码构建和模型选择。计划中的 `tui-v0.1.0` Preview [独立发行](docs/development/ReleaseProcess.md)，公开发布并核验后再提供下载入口。

## 开发

### 仓库结构

| 包 | 职责 |
| --- | --- |
| [`packages/core`](packages/core/README.md) | 运行时语义与契约 |
| [`packages/agent`](packages/agent/README.md) | Rust Agent SDK 与本地执行适配器 |
| [`packages/sdk`](packages/sdk/README.md) | 类型化 TypeScript 会话客户端 |
| [`packages/cli/runtime`](packages/cli/runtime/README.md) | 进程内本地 Runtime |
| [`packages/sqlite`](packages/sqlite/README.md) | SQLite RuntimeStore 适配器 |
| [`packages/mcp`](packages/mcp/README.md) | MCP 适配器 |
| [`packages/model-catalog`](packages/model-catalog/README.md) | Rust 模型目录 |
| [`packages/model-http`](packages/model-http/Cargo.toml) | 共享模型 HTTP 与流传输 |
| [`packages/electron-shell`](packages/electron-shell/README.md) | 暂未启用的 Electron 底座 |
| [`packages/cli`](packages/cli/README.md) | 交互终端、Print、JSON 和 RPC 入口 |
| [`packages/ui`](packages/ui/README.md) | 共享前端基础 |
| [`packages/visuals`](packages/visuals/package.json) | 共享可视化渲染 |
| [`packages/workspace/api`](packages/workspace/api/README.md) | 托管控制平面 |
| [`packages/workspace/runtime`](packages/workspace/runtime/README.md) | 托管 Runtime 适配器 |
| [`packages/workspace/executor`](packages/workspace/executor/README.md) | 托管执行代理与沙箱工具 |
| [`packages/workspace/web`](packages/workspace/web/README.md) | 托管 Web 界面 |
| [`packages/workspace/documents`](packages/workspace/documents/README.md) | 材料处理服务 |

`system-skills/` 为本地产品内置 Skill，`skills/system/` 为托管产品内置 Skill，两者均不属于 workspace 包。各包 README 目前仅提供英文版本。

目录及产品边界见[源码统一说明](docs/development/SourceUnification.md)，托管产品文档见[Workspace 文档索引](docs/workspace/README.md)。根目录统一依赖与 Compose 入口，各产品分别构建、验证和发行。

### 从源码构建

环境要求：`rust-toolchain.toml` 指定的 Rust、Node.js 22.21.0、pnpm 12.10.1 和 Python 3.12。

```sh
python3 scripts/ci.py Source
```

Windows 使用 `python`。跨平台源码检查见[开发指南](docs/development/Building.md)；完整 Windows 构建和首次运行说明见 [Windows 配置指南](docs/getting-started/Windows.md)。运行时和测试无需安装 Plugin。TUI 发行包内置本仓库的公开 System Skills；其他扩展仍是单独版本化的资源。

## 文档

请从[文档索引](docs/README.md)开始，按用户配置、运行时概念、公共契约、开发和发布验证查阅。文档正文目前主要使用英文。

## 参与贡献

欢迎贡献。小范围文档修正可直接提交 PR；Bug 修复请关联有复现步骤的 Issue。新功能、较大 UI 调整和架构变更应先通过 Issue 与维护者确认方向，再开始实现。贡献提交使用 DCO sign-off，PR 通过 CI 和审查后合入。

贡献政策及许可证说明见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 许可证

Copyright (C) 2026 EchoTrigger。所有权声明见 [COPYRIGHT](COPYRIGHT)。

除文件或声明另有说明外，本仓库原创源代码和文档采用 [GNU Affero General Public License v3.0 only](LICENSE) 许可。

所有自有包采用同一许可证。包的许可范围及第三方材料说明见 [LICENSING.md](LICENSING.md)。

Centaeris 名称、标志和官方视觉标识不在 AGPL 授权范围内，软件许可证不授予商标权。第三方材料保留各自声明的许可证。

捆绑字体的许可证索引见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
