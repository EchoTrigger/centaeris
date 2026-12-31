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

Allow space for PostgreSQL, Redis, versioned RustFS objects, documents, images and concurrent tasks. The document processor uses runsc. Chat runs in the API image's `chat-worker` service and needs no Docker socket or local tool host.

为 PostgreSQL、Redis、RustFS 对象及历史版本、文档、镜像和并发任务预留空间。文档处理器使用 runsc。`chat-worker` 使用 API 镜像执行对话，无需挂载 Docker 套接字或启用本地工具。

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

`doctor` checks the host without modifying it. Review the `init` plan and type `yes` to proceed. The installer writes the protected `.env` and instance records, pulls images by digest, and checks quotas and reflinks. It prepares the database, indexes, versioned bucket and service identity. It also probes the isolated document processor and verifies its registration in PostgreSQL.

`doctor` 只读检查宿主。核对 `init` 的操作清单后输入 `yes`。安装器写入受保护的 `.env` 和实例记录，按摘要拉取镜像，实测配额和 reflink。随后准备数据库、索引、启用版本控制的存储桶及独立服务身份，探测隔离的文档处理器并核验 PostgreSQL 中的注册结果。

`api-init` and `document-processor` should exit successfully. Check that `api`, `chat-worker` and `web` stay up. `api-init` 和 `document-processor` 是一次性任务，应成功退出。确认 `api`、`chat-worker` 和 `web` 保持运行。

### Optional local tools · 可选本地工具

To enable local commands, follow `scripts/workspace/local-compute/Srt.md` in the verified source ZIP. After preparing the toolchain and enabling its systemd socket, run the following command in the installation directory. Only `chat-worker` receives the socket. Use the same two files for later Compose operations.

如需运行本地命令，请按已验证源码包中的 `scripts/workspace/local-compute/Srt.md` 准备工具链并启用 systemd 套接字。在安装目录执行以下命令。只有 `chat-worker` 挂载该套接字。后续 Compose 操作也使用这两个文件。

~~~bash
docker compose -f compose.yaml -f docker-compose.local.yml up -d
~~~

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

Upload a PDF and ask about a specific passage. Open the citation to check the file, page and highlighted text. If local tools are enabled, ask the agent to create a small text file and report its size.

上传 PDF，针对一段内容提问。点击引用，核对文件、页码和高亮原文。启用本地工具后，还可以让智能体创建小文本文件并报告大小。

## Upgrade an existing installation · 升级已有实例

This upgrade applies to a matching installation managed by the earlier installer with `environment-host-supervisor.service`. Keep the same Docker daemon, data root and volumes. Verify the new bundle as above and extract it to a separate root-owned directory with mode `0700`. Keep the original directory intact.

此升级路径适用于原安装器创建、带有 `environment-host-supervisor.service` 的实例。保留原 Docker 守护进程、数据目录和卷。按前述步骤验证新包，另建权限为 `0700` 的 root 专属目录解压，原目录保持不变。

1. Block new requests and wait for current work to finish. In the original directory, check for standby containers. An idle deployment can still have one. 暂停新请求并等待在途任务完成。在旧目录检查待机容器，即使所有任务已结束也可能仍有预热实例。

   ```sh
   docker compose exec -T postgres sh -ec 'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT count(*) FROM runtime.prewarm_slots"'
   ```

   If the count is positive, run `docker compose restart runtime` on the original Docker daemon. The old service reconciles its containers on startup. Wait for startup and repeat the query. Stop the upgrade if the query fails or the count stays above zero. Leave the records intact for recovery. 若计数大于零，在原 Docker 守护进程上重启旧 runtime，由它在启动时回收待机容器。等启动完成后复查。查询失败或计数未归零时停止升级，保留记录以便恢复。

   Verify a matched backup of the original installation, `/etc/centaeris`, PostgreSQL, exact object versions, keys and application volumes. 核验原安装目录、`/etc/centaeris`、数据库、对象版本、密钥和应用卷的同一恢复点备份。
2. In the original installation directory, run `docker compose down` without `--volumes`. Stop and disable the old service with `systemctl disable --now environment-host-supervisor.service`. 在旧目录停止原编排并保留所有卷，停用旧宿主服务。
3. In the new directory, run `./centaeris doctor` and `./centaeris upgrade`. Review the plan before confirming. The installer verifies ownership, rotates the database password and internal API token, restarts the database and runs migrations. It retains the authorization signing key to verify historical citations. 在新目录核对升级计划。安装器验证实例身份，更新数据库密码和内部 API 令牌，保留历史引用验签需要的授权签名密钥，重启数据库并执行迁移。
4. After success, start the new services with `docker compose up -d`. Verify sign-in, chat history, model access, files and citations before restoring traffic. 升级成功后启动服务，核验账号、对话历史、模型、文件及引用，再恢复流量。

If interrupted, keep the previous installation stopped. Retry `./centaeris upgrade` in the same new directory using the same verified bundle. To roll back, restore the entire matching backup before starting the old services. 升级中断时保持旧服务停用，在新目录使用同一安装包重试升级。回退前必须完整恢复同一备份。

## Recovery · 恢复

| Symptom / 情况 | Action / 操作 |
| --- | --- |
| `doctor` fails / 宿主检查失败 | Correct the reported prerequisite before retrying. 根据提示补齐宿主条件，再运行检查。 |
| `init` stops / 初始化中断 | For processor errors, check the image, runsc and PostgreSQL. Retry `./centaeris init` from the original directory with the same bundle, daemon, volumes and secrets. 保留原包、Docker 实例、卷和密钥，在原目录重试。若文档处理器注册失败，检查文档镜像、runsc 和 PostgreSQL。 |
| No response after creating the administrator / 创建后未收到响应 | Reload and sign in if setup completed. The installer cannot reset an account. 刷新页面，若已完成请直接登录。安装器不能重置账号。 |
| Later starts / 日常启动 | Run `docker compose up -d` in the instance directory. 在实例目录启动，无需提供初始管理员密码。 |
| Conflicting state / 实例状态冲突 | Stop and restore a matching backup. Never use `docker compose down --volumes` for recovery. 停止操作，成组恢复匹配的备份。禁止删卷重试。 |

The [RustFS CLI v0.1.40](https://github.com/rustfs/cli/releases/tag/v0.1.40) ships with Apache and MIT notices under `host/`. 随包附带的 RustFS CLI 许可证位于 `host/`，详见对应源码包。
