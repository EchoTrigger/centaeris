# Self-hosted Workspace · 自托管工作台

Install Workspace on a dedicated Debian 13 amd64 host. Use a local browser or SSH forwarding. You need no domain, certificate, source checkout or compiler.

在 Debian 13 amd64 专机上安装 Workspace，通过本机浏览器或 SSH 转发访问。无需域名、证书、源码仓库或编译工具。

**Restrict access before starting.** Anyone who can reach the installation page can create the first administrator. Until the administrator signs in, allow only the installer to access the host and forwarded port. Never expose this HTTP service to the LAN or the internet.

**启动前请限制访问。** 能访问安装页面的人都可以创建首位管理员。首次登录前，仅允许安装人员访问宿主机和转发端口。请勿向局域网或公网开放这个 HTTP 服务。

## Before downloading · 宿主准备

| Check / 检查项 | Requirements / 要求 |
| --- | --- |
| Host / 宿主 | Clean Debian 13 amd64 / 全新专机，systemd、util-linux、coreutils、xfsprogs |
| Docker | Docker Engine 28+ and Compose plugin / Compose 插件，classic `overlay2`，`/run/docker.sock`，protected exec-root / 受保护的 `/run/docker` |
| Docker data root / Docker 数据目录 | XFS，`ftype=1`，`reflink=1`，enforced project quotas / 强制执行项目配额 `pquota` |
| Kernel / 内核 | cgroup v2，CPU and memory PSI / CPU 与内存 PSI |
| [gVisor](https://gvisor.dev/docs/user_guide/install/) | `runsc`，`containerd-shim-runsc-v1`，`gvisor-bin/`，`--overlay2=none`，`--in-sandbox-cgroup=v2` |
| Network / 网络 | Free loopback port / 本机回环端口 `6767` 可用。Access to image registries and the model provider / 可访问镜像仓库与模型服务 |

Use the local system Docker daemon with an explicit exec-root. Check the actual storage driver. The [containerd image store](https://docs.docker.com/engine/storage/containerd/) reports `overlayfs`, which fails the storage check. Register the absolute path to `runsc`, include `--overlay2=none` exactly once and keep the complete runtime under root protection. The installer never formats disks, moves Docker data, edits daemon settings or adopts another deployment.

使用本机系统级 Docker，显式设置 exec-root。确认实际存储驱动为经典 `overlay2`。若显示 `overlayfs`，宿主检查将失败。用绝对路径注册 `runsc`，仅指定一次 `--overlay2=none`，确保只有 root 能修改整套运行时。安装器不会格式化磁盘、迁移 Docker 数据、修改守护进程配置或接管已有部署。

Allow space for PostgreSQL, Redis, versioned RustFS objects, documents, images and concurrent tasks. Each new sandbox has limits of 8 GiB RAM, two CPUs and 10 GiB of writable storage. Allow additional host memory beyond the 12 GiB global budget.

为 PostgreSQL、Redis、RustFS 对象及历史版本、文档、镜像和并发任务预留空间。新建沙箱的资源上限为 8 GiB 内存、两个 CPU 和 10 GiB 可写空间。除全局 12 GiB 内存预算外，还需为宿主系统预留内存。

## Verify the package · 获取并验证安装包

**Actions candidates / Actions 候选包** — Follow [candidate acceptance / 候选验收](Candidate.md) for the exact commit, including verification, registry access and installation. Then continue at [Open Workspace / 访问工作台](#open-workspace--访问工作台). 候选包请按对应提交的验收指南完成验签、镜像授权和安装，然后直接访问工作台。

**Published versions / 已发布版本** — Use the following steps only when the Workspace release is available. On a trusted workstation, save all four files from the same GitHub Release in a new directory. Copy the product tag (`VERSION`) and full source commit (`REVISION`) from the release notes independently of the manifest.

仅在 Workspace 版本发布后使用以下步骤。在可信工作站新建目录，下载同一 GitHub Release 的四个文件。从发行说明获取完整产品标签和源码提交，分别设为 `VERSION` 和 `REVISION`。请勿从待验清单推断这两个值。

- `centaeris-<VERSION>-linux-amd64.tar.gz`
- `centaeris-source.zip`
- `release.json`
- `release.sigstore.json`

Run in Bash with Cosign 3.1.5, jq and sha256sum. Stop if any check fails. 在下载目录用 Bash 执行，任一检查失败请停止。

~~~bash
set -euo pipefail
: "${VERSION:?Set the workspace-v product tag}"
: "${REVISION:?Set the 40-character source SHA}"
[[ $VERSION =~ ^workspace-v[0-9]+\.[0-9]+\.[0-9]+$ && $REVISION =~ ^[0-9a-f]{40}$ ]]
bundle="centaeris-$VERSION-linux-amd64.tar.gz"
cosign verify-blob --bundle release.sigstore.json \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity https://github.com/EchoTrigger/centaeris/.github/workflows/release-product.yml@refs/heads/main \
  --certificate-github-workflow-sha "$REVISION" release.json
jq -e --arg v "$VERSION" --arg r "$REVISION" --arg b "$bundle" '
  .repository == "EchoTrigger/centaeris" and .version == $v and
  .revision == $r and .platform == "linux/amd64" and
  (.sha256 | keys) == ([$b, "centaeris-source.zip"] | sort) and
  all(.sha256[]; test("^[a-f0-9]{64}$"))' release.json
jq -r '.sha256 | to_entries[] | "\(.value)  \(.key)"' release.json | sha256sum --check --strict
sha256sum "$bundle" > SHA256SUMS
~~~

## Initialize and start · 初始化与启动

Transfer the verified tarball and `SHA256SUMS` over a trusted channel to a new root-only directory on the host. In that directory, open a private, unrecorded root Bash session and set `VERSION` to the same tag. Keep the extracted directory for the lifetime of this instance.

通过可信通道将已验证的安装压缩包和 `SHA256SUMS` 传至宿主机上仅 root 可访问的新目录。在该目录打开不录屏、不记录输入的 root Bash 会话，重新设置同一 `VERSION`。请长期保留解压后的实例目录。

~~~bash
set -euo pipefail
umask 077
[[ $VERSION =~ ^workspace-v[0-9]+\.[0-9]+\.[0-9]+$ ]]
bundle="centaeris-$VERSION-linux-amd64.tar.gz"
test "$(sha256sum "$bundle")" = "$(cat SHA256SUMS)"
mkdir -m 0700 /opt/centaeris-workspace
tar --no-same-owner --same-permissions -xzf "$bundle" -C /opt/centaeris-workspace
cd /opt/centaeris-workspace/centaeris
./centaeris doctor
./centaeris init
docker compose up -d
docker compose ps --all
~~~

`doctor` runs read-only checks. Review the plan in `init` and type `yes` to proceed. It generates a protected `.env` and instance secrets, records identity in `/etc/centaeris`, pulls images by digest and tests quotas and reflinks. It installs HostSupervisor, the static execution helper, a systemd unit and a private runtime directory rule. It prepares the database, migrations, indexes and versioned bucket with a dedicated service identity. A one-off sandbox task probes the document processor and verifies its registration in PostgreSQL.

`doctor` 只读检查宿主。核对 `init` 的操作清单后，输入 `yes` 确认。安装器生成受保护的 `.env` 和独立密钥，在 `/etc/centaeris` 记录实例身份，按摘要拉取镜像并实测配额和 reflink。随后安装 HostSupervisor、静态执行组件、systemd 服务和私有运行目录规则，准备数据库、迁移、索引、启用版本控制的存储桶及独立服务身份。一次性任务在沙箱中探测文档处理器，并核验其在 PostgreSQL 中的注册结果。

Expect `api-init`, `workspace-general` and `document-processor` to exit successfully. Long-running services should stay up. 上述短任务应正常退出，常驻服务应保持运行。

## Open Workspace · 访问工作台

For a remote server, verify the SSH host fingerprint, replace `user@server` and run this on the browser machine. Keep the tunnel open.

使用远程宿主时，核对 SSH 主机指纹，将 `user@server` 替换为实际登录地址。在浏览器所在电脑执行以下命令并保持隧道开启。

~~~sh
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:6767:127.0.0.1:6767 user@server
~~~

Open [http://localhost:6767](http://localhost:6767) in a trusted browser. Keep DEBUG off. SSO and email password reset are disabled for this local setup.

在可信浏览器打开上述地址。保持 DEBUG 关闭。本地访问模式下，单点登录和邮件重置密码均已停用。

## Create the administrator · 创建管理员

Enter the administrator email, password and confirmation. Use at least 15 characters. Avoid common passwords, numbers alone and passwords similar to your email. Select **Create administrator and workspace**, then sign in. The setup page closes once the transaction succeeds.

填写管理员邮箱、密码和确认密码。密码至少 15 个字符，不能为纯数字、常见密码或与邮箱过于相似。点击“创建管理员和工作区”，随后登录。完成初始化后，安装入口自动关闭。

## Connect a model · 配置模型

In Settings, select or add a provider, enter its credentials and save. Select an available model in a new chat.

在设置中选择或添加供应商，填写凭据并保存。新建对话，选择可用模型。

## Try a PDF · 上传第一份资料

Upload a PDF and ask a question about a specific passage. Open the citation in the answer to check the file, page and highlighted text. To test the sandbox, ask the agent to create a small text file and report its size.

上传 PDF，针对其中一段内容提问。点击回答中的引用，核对文件、页码和高亮原文。还可以让智能体在沙箱中创建一个小文本文件并报告文件大小，验证隔离任务能否完成。

## Recovery · 恢复

| Symptom / 情况 | Action / 操作 |
| --- | --- |
| `doctor` fails / 宿主检查失败 | Correct the reported prerequisite before retrying. 根据提示补齐宿主条件，再运行检查。 |
| `init` stops / 初始化中断 | For processor errors, check the image, runsc and PostgreSQL. Retry `./centaeris init` from the original directory with the same bundle, daemon, volumes and secrets. 保留原包、Docker 实例、卷和密钥，在原目录重试。若文档处理器注册失败，检查文档镜像、runsc 和 PostgreSQL。 |
| No response after creating the administrator / 创建后未收到响应 | Reload and sign in if setup completed. The installer cannot reset an account. 刷新页面，若已完成请直接登录。安装器不能重置账号。 |
| Later starts / 日常启动 | Run `docker compose up -d` in the instance directory. 在实例目录启动，无需提供初始管理员密码。 |
| Conflicting state / 实例状态冲突 | Stop and restore a matching backup. Never use `docker compose down --volumes` for recovery. 停止操作，成组恢复匹配的备份。禁止删卷重试。 |

Back up `.env`, host configuration, instance records, keys, PostgreSQL, exact object versions and application volumes together. The installer supports fresh installations and retries only.

请将 `.env`、宿主配置、实例记录、密钥、PostgreSQL、对应版本的对象及应用卷一起备份。安装器仅支持全新安装和原实例重试。

The [RustFS CLI v0.1.40](https://github.com/rustfs/cli/releases/tag/v0.1.40) ships with Apache and MIT notices under `host/`. 随包附带的 RustFS CLI 许可证位于 `host/`，详见对应源码包。
