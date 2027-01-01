<p align="center">
  <img src="assets/centaeris-mark.svg" width="112" alt="Centaeris 标志">
</p>

# Centaeris

[English](README.md) | 简体中文

在浏览器里跨文档提问，点击引用核对原文。团队可以在工作区内使用已获授权的模型、共享资料、技能和 MCP 工具。

[Workspace 自托管](docs/workspace/operations/SelfHosting.md) · [文档](docs/README.md) · [架构](docs/workspace/architecture/Architecture.md) · [许可证](LICENSE) · [问题与建议](https://github.com/EchoTrigger/centaeris/issues)

![Web 工作台综合两份资料回答校园雨水花园选址与植物搭配问题，右侧高亮显示选中引用的原文。](assets/workspace-citations.png)

[观看 10 秒演示](assets/workspace-demo.mp4) · [查看首次安装界面](assets/workspace-install.png)

截图与静音演示来自真实 Web 界面，使用合成数据和模拟 API 响应。演示依次打开两条引用，对照校园雨洪调研和植物配置手册中的原文。

## Workspace 自托管

在自己的服务器上部署 Centaeris，通过浏览器管理工作区、接入模型、上传资料并执行智能体任务。你可以为成员分配共享资料的访问权限。

安装器面向 Debian 13 amd64 专用服务器。宿主需要 Docker Engine 28 或更高版本、Docker Compose、cgroup v2 和 `runc`。API 和对话 Worker 使用同一镜像。普通对话无需启动本地计算环境。启用本地工具后，宿主服务按需执行命令。每份文档都在独立容器中处理，根文件系统只读，网络禁用。

[查看自托管指南](docs/workspace/operations/SelfHosting.md)

## 开发

| 源码 | 职责 |
| --- | --- |
| [Web](packages/workspace/web/) | 浏览器界面 |
| [API](packages/workspace/api/) | 工作区权限、会话、模型策略和存储 |
| [Agent Worker](packages/workspace/agent-worker/) | TypeScript 智能体执行与工具调用 |
| [本地计算](packages/workspace/local-compute/) | 可选的本地工具依赖 |
| [文档处理器](packages/workspace/documents/) | 在隔离环境中处理文档，供检索和引用使用 |
| [安装器](packages/workspace/installer/) | 宿主检查、首次安装与升级 |

参阅[源码构建](docs/development/Building.md)、[测试指南](docs/development/Testing.md)和[源码职责划分](docs/development/SourceUnification.md)。

## 参与贡献

欢迎贡献。小范围文档修正可直接提交 PR；Bug 修复请关联有复现步骤的 Issue。新功能、较大 UI 调整和架构变更应先通过 Issue 与维护者确认方向，再开始实现。贡献提交使用 DCO sign-off，PR 通过 CI 和审查后合入。

贡献政策及许可证说明见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 许可证

Copyright (C) 2026 EchoTrigger。所有权声明见 [COPYRIGHT](COPYRIGHT)。

除文件或声明另有说明外，本仓库原创源代码和文档采用 [GNU Affero General Public License v3.0 only](LICENSE) 许可。

所有自有包采用同一许可证。包的许可范围及第三方材料说明见 [LICENSING.md](LICENSING.md)。

Centaeris 名称、标志和官方视觉标识不在 AGPL 授权范围内，软件许可证不授予商标权。第三方材料保留各自声明的许可证。

捆绑字体的许可证索引见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
