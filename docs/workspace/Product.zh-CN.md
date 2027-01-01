# Centaeris Workspace

[English](Product.md) | 简体中文

在浏览器里提问、检索已授权的资料、查看引用和使用工具。工作区管理员配置模型和成员权限。

超级用户通过经过验证的 ZIP 安装插件；Workspace 镜像构建上下文不包含扩展源码仓库。

## 外观

在 **设置 → 通用 → 主题** 中选择跟随系统、暗色或浅色。默认跟随系统；手动选择会在当前设备记住，并优先于系统变化。正文与过程标题为 14px，过程详情、代码和表格为 13px。每个主题中的过程标题和内容使用同一种灰色。

## 界面语言

Workspace 使用 `react-i18next` 支持英文和简体中文，默认简体中文。在**设置 → 通用 → 语言**中切换，选择会保存在当前浏览器中。登录页面也提供语言选择。切换界面语言会保留草稿，不会翻译用户内容、模型回复、命令或协议标识。

翻译资源位于 `packages/workspace/web/src/locales/`。运行 `pnpm --filter web run test:unit` 检查资源键、插值参数和单复数。主要浏览器回归测试明确选择英文；专门的语言测试覆盖默认中文、切换和持久化。

## 安装和开发

参阅[安装与升级指南](operations/SelfHosting.md)和[源码构建](../development/Building.md)。
普通对话由 API 和对话 Worker 处理。需要执行本地命令时，可单独启用本地工具。
[文档处理器](operations/DocumentProcessing.md)使用独立的镜像和隔离配置。

## 参与贡献

欢迎贡献。小范围文档修正可直接提交 PR；Bug 修复请关联有复现步骤的 Issue。新功能、较大 UI 调整和架构变更应先通过 Issue 与维护者确认方向，再开始实现。贡献提交使用 DCO sign-off，PR 通过 CI 和审查后合入。

贡献政策及许可证说明见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 许可证

除文件或声明另有说明外，本仓库原创源代码和文档采用 [GNU Affero General Public License v3.0 only](../../LICENSE) 许可。

Centaeris 名称、标志和官方视觉标识不在 AGPL 授权范围内，软件许可证不授予商标权。第三方材料保留各自声明的许可证。
