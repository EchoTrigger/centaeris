Centaeris Workspace is a self-hosted agent workspace for individuals and organizations.

- Ask questions across documents and follow citations to the original passages.
- Connect model services, MCP tools and skills.
- Enable local tools on a prepared host.
- Manage workspaces, members and access to shared documents in the browser.

### Install on Debian 13 amd64

Follow the [self-hosting guide](@GUIDE@) to check the host, verify the signature
and file hashes, and extract the installer. Use the following release identifiers.

```bash
export VERSION='@TAG@'
export REVISION='@SHA@'
```

From the extracted `centaeris` directory, run these commands as root.

```bash
./centaeris doctor
./centaeris init
docker compose up -d
```

Open [localhost:6767](http://localhost:6767) locally or through an SSH tunnel.
Restrict access to the installer until you create the administrator account.
Sign in and connect a model in the workspace.

---

Centaeris Workspace 是面向个人和组织的自托管智能体工作台。

- 跨文档提问，点击引用核对原文。
- 接入模型服务、MCP 工具和技能。
- 在配置好工具链的宿主上启用本地工具。
- 通过浏览器管理工作区、成员和共享资料的访问权限。

### 在 Debian 13 amd64 上安装

按[自托管指南](@GUIDE@)检查宿主环境，使用以下版本信息验证签名和文件摘要，再解压安装包。

```bash
export VERSION='@TAG@'
export REVISION='@SHA@'
```

进入解压后的 `centaeris` 目录，以 root 身份运行以下命令。

```bash
./centaeris doctor
./centaeris init
docker compose up -d
```

在本机或通过 SSH 转发打开 [localhost:6767](http://localhost:6767)。创建管理员前，仅允许安装人员访问该页面。登录后，在工作台中配置模型服务。

### Release files / 发行文件

| File / 文件 | Contents / 内容 |
| --- | --- |
| `centaeris-@TAG@-linux-amd64.tar.gz` | Workspace installer / Workspace 安装包 |
| `centaeris-source.zip` | Corresponding source / 对应源码 |
| `release.json` | Signed manifest and image digests / 发行清单及镜像摘要 |
| `release.sigstore.json` | Signature bundle / 签名验证文件 |

[AGPL-3.0-only](@LICENSE@) · [Source / 源码](@ROOT@)
