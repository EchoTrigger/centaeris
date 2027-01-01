# Self-hosted Workspace · 自托管工作台

Install Workspace on a dedicated Debian 13 amd64 host. Use a local browser or SSH forwarding. You need no domain, certificate, source checkout or compiler.

在 Debian 13 amd64 专机上安装 Workspace，通过本机浏览器或 SSH 转发访问。无需域名、证书、源码仓库或编译工具。

**Restrict access before starting.** Anyone who can reach the installation page can create the first administrator. Until the administrator signs in, allow only the installer to access the host and forwarded port. Never expose this HTTP service to the LAN or the internet.

**启动前请限制访问。** 能访问安装页面的人都可以创建首位管理员。首次登录前，仅允许安装人员访问宿主机和转发端口。请勿向局域网或公网开放这个 HTTP 服务。

## Before downloading · 宿主准备

| Check / 检查项 | Requirements / 要求 |
| --- | --- |
| Host / 宿主 | Dedicated Debian 13 amd64, at least 4 CPUs / Debian 13 amd64 专机，至少 4 核 |
| Docker | Docker Engine 28+, Compose plugin, local socket `/run/docker.sock`, `runc` / 本机 Docker、Compose 插件和 `runc` |
| Kernel / 内核 | cgroup v2 |
| Network / 网络 | Free loopback port / 本机回环端口 `6767` 可用。Access to image registries and the model provider / 可访问镜像仓库与模型服务 |

Use the local system Docker daemon. Both the classic and containerd image stores work. The installer leaves the daemon settings and existing storage intact. Keep the original Docker data root and volumes when upgrading. For historical `directoryV1` snapshots, retain the original pool ID and its `workspace-directory` volume.

使用本机系统级 Docker，可使用经典镜像存储或 containerd 镜像存储。安装器不会改动守护进程配置或迁移存储。升级时保留原 Docker 数据目录和卷。已有 `directoryV1` 快照的实例还需保留原存储池标识及对应的 `workspace-directory` 卷。

Allow space for PostgreSQL, Redis, versioned RustFS objects, documents, images and concurrent tasks. Each document runs under `runc` in a separate container with a read-only root and no network. The `chat-worker` service uses the API image. Chat requires neither the Docker socket nor the local tool host.

为 PostgreSQL、Redis、RustFS 对象及历史版本、文档、镜像和并发任务预留空间。每份文档都在独立的 `runc` 容器中处理，根文件系统只读，网络禁用。`chat-worker` 使用 API 镜像执行对话，无需挂载 Docker 套接字或启用本地工具。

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
~~~

Choose one mode **before the first `init`**. Keep the same choice if you retry. For chat, search and document processing without local commands, run the following commands. For local commands, skip this block and use [Optional local tools](#optional-local-tools--可选本地工具).

**首次执行 `init` 前**选择安装方式，重试时保持原选择。只需对话、检索和文档处理时执行下列命令。需要本地命令时跳过此段，按[可选本地工具](#optional-local-tools--可选本地工具)操作。

~~~bash
./centaeris init
docker compose up -d
docker compose ps --all
~~~

`doctor` checks the host without modifying it. Review the `init` plan and type `yes` to proceed. The installer writes the protected `.env` and instance records, then pulls images by digest. Before database migration it checks the document container's isolation settings and verifies a sample conversion. It prepares the database, indexes, versioned bucket and service identity, then verifies processor registration in PostgreSQL.

`doctor` 只读检查宿主。核对 `init` 的操作清单后输入 `yes`。安装器写入受保护的 `.env` 和实例记录，按摘要拉取镜像。在数据库迁移前，安装器检查文档容器隔离配置，并转换示例文件、核对输出。随后准备数据库、索引、启用版本控制的存储桶及独立服务身份，核验 PostgreSQL 中的文档处理器注册结果。

`api-init` and `document-processor` should exit successfully. Check that `api`, `chat-worker` and `web` stay up. `api-init` 和 `document-processor` 是一次性任务，应成功退出。确认 `api`、`chat-worker` 和 `web` 保持运行。

### Optional local tools · 可选本地工具

Use a host with systemd, user namespaces and cgroup v2 CPU, memory and PID controllers. Local commands share the host kernel. The installer extracts the SRT toolchain from the pinned API image and sets up the `centaeris-local` account and systemd socket. Only `chat-worker` mounts the socket directory, read-only.

宿主需支持 systemd、用户命名空间及 cgroup v2 的 CPU、内存和进程数限制。本地命令共享宿主内核。安装器从固定摘要的 API 镜像提取 SRT 工具链，配置 `centaeris-local` 专用账号和 systemd 套接字。只有 `chat-worker` 只读挂载套接字目录。

~~~bash
./centaeris init --local
docker compose -f compose.yaml -f docker-compose.local.yml up -d
docker compose -f compose.yaml -f docker-compose.local.yml ps --all
./centaeris doctor --local
~~~

Keep both `-f` arguments for all later Compose commands. After startup, `doctor --local` asks the running chat worker to write and reopen a workbook in a temporary sandbox.

此后执行 Compose 命令都保留这两个 `-f` 参数。启动后，`doctor --local` 通过实际运行的对话 Worker 在临时沙箱中写入并重新打开工作簿。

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

## Offline backup · 离线备份

Block new requests. Let active chats, model calls, title jobs, document processing and uploads finish. In the active release directory, run `docker compose down`. Keep all volumes. Leave the source PostgreSQL image on the host for the offline check.

暂停新请求。等待对话、模型调用、标题生成、文档处理和上传全部结束。在当前发行目录执行 `docker compose down`，保留全部卷。保留本机原 PostgreSQL 镜像供离线检查使用。

For a standalone backup, run `./centaeris backup` in the same directory. Record the printed path under `/var/backups/centaeris/`. Keep its directory name, the SHA-256 of `manifest.json`, separately from the backup. After success, restart the same release with `docker compose up -d`.

单独备份时，在原目录执行 `./centaeris backup`。记录输出的 `/var/backups/centaeris/` 下的路径。目录名是 `manifest.json` 的 SHA-256，请另行保存。成功后执行 `docker compose up -d` 重新启动原版本。

The recovery point contains secrets, installation records, release files, PostgreSQL, all RustFS versions and persistent volumes. Restore recreates empty upload scratch space. Reserve space for a full copy on the backup filesystem and another under the Docker data root for restore. Keep the verified release archive and access to its pinned images.

恢复点含密钥、安装记录、发行文件、PostgreSQL、RustFS 全部对象版本和持久卷。恢复时将重新创建空的上传临时目录。备份文件系统和恢复目标的 Docker 数据目录各需预留一份完整副本的空间。保留已验证的发行压缩包及对应镜像的拉取权限。

## Upgrade an existing installation · 升级已有实例

Keep the original release directory, Docker daemon, data root and volumes. Verify the new package and extract it to a separate root-owned directory with mode `0700`. Do not change the PostgreSQL major version. If your installation uses `environment-host-supervisor.service`, follow [Legacy upgrade](#legacy-upgrade--旧版宿主服务升级) instead.

保留原发行目录、Docker 守护进程、数据目录和卷。核验新包后，另建权限为 `0700` 的 root 专属目录解压。保持 PostgreSQL 主版本不变。使用 `environment-host-supervisor.service` 的实例按[旧版宿主服务升级](#legacy-upgrade--旧版宿主服务升级)操作。

1. Drain and stop the original release as for an [offline backup](#offline-backup--离线备份). Leave it stopped. 按[离线备份](#offline-backup--离线备份)的要求排空并停止原服务，保持停机。
2. In the new directory, run `./centaeris doctor`, then `./centaeris upgrade`. Save the automatic recovery point path and digest. The installer preserves the installation ID, credentials and recorded local tools choice. 在新目录执行 `./centaeris doctor` 和 `./centaeris upgrade`。记录自动生成的恢复点路径和摘要。升级保留安装标识、凭据和已记录的本地工具选项。
3. After success, run the Compose command printed by the installer. If enabled, check local tools with `./centaeris doctor --local`. Verify sign-in, permissions, model access, chat history, file versions and citations before resuming traffic. 升级成功后执行安装器提示的 Compose 命令。启用本地工具时运行 `./centaeris doctor --local`。核对登录、权限、模型访问、历史对话、文件版本和引用后再恢复流量。

If interrupted, keep the original release stopped. Rerun `./centaeris upgrade` in the same new directory. The installer checks the existing recovery point before resuming a pending upgrade. Earlier releases without a recorded local tools choice default to the base deployment. For a manual installation, drain the worker, stop and disable its socket, and preserve the two old systemd unit files outside the unit directory before upgrading. After the upgrade, take the project down without deleting volumes. Run `./centaeris init --local` in the new directory to enable managed local tools, then start with both Compose files.

升级中断时保持原服务停用，在同一新目录重试 `./centaeris upgrade`。继续未完成的升级前，安装器会核验已有恢复点。早期版本未记录本地工具选项，升级时默认使用基础部署。若原先为手工部署，排空对话 Worker，停止并禁用本地计算 socket，将两个旧 systemd 单元文件移出单元目录并妥善保存后再升级。升级后停服保留卷，在新目录执行 `./centaeris init --local` 启用托管的本地工具，再用两个 Compose 文件启动。

If enabling local tools is interrupted, keep traffic blocked. Repeat `./centaeris init --local` or restore the previous recovery point. 启用本地计算中断时保持停流，重复执行 `./centaeris init --local` 或恢复之前的备份。

### Legacy upgrade · 旧版宿主服务升级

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

### Restore a recovery point · 恢复数据

**Keep traffic blocked.** Restore makes the selected data active. Changes made after the backup will no longer be available in the running instance. Keep the original host offline while testing another host. Never roll back a migrated database by switching images alone.

**恢复期间保持停流。** 恢复后系统使用所选恢复点的数据，不能再访问备份后的变更。异机验证时保持原实例离线。数据库迁移后禁止仅靠切换镜像回退。

1. On the same host, drain the current release and run `docker compose down` from its directory. For an interrupted upgrade use the exact recovery point at its original path. On a fresh host, leave the target uninitialized. 同机回退时排空当前版本，在其目录执行 `docker compose down`。升级中断时使用原路径下该次升级的恢复点。异机恢复请使用尚未初始化的空白宿主。
2. Transfer the entire recovery point over a trusted channel. Preserve its name, numeric owners, permissions, timestamps, hard links, ACLs and extended attributes. Keep the directory root-only with mode `0700`. Verify the digest against the independent record. 通过可信通道传输完整恢复点，保留目录名、数字属主、权限、时间戳、硬链接、ACL 和扩展属性。恢复点目录归 root 所有，权限为 `0700`。对照另存的记录核验摘要。
3. Use the verified release matching the backup. On a new host, extract it separately without running `init`. In that release directory, run the commands below. 使用备份对应的已验证发行包。在新宿主单独解压，不要先执行 `init`。进入该发行目录后执行以下命令。

When restoring a base deployment over a local-tools installation, the installer verifies the managed units, disables the socket and retains the unit files in `/etc/centaeris`. It stops if the files have changed. 从本地计算部署回退到基础部署时，安装器核验托管单元，停用 socket，并把单元文件保留在 `/etc/centaeris`。发现自定义修改时停止回退。

If the matching release predates `restore`, stay in its directory. For the last command, invoke the newer verified `centaeris` by absolute path. Run the original `./centaeris init` only when prompted after restore.

若原版本尚无 `restore` 命令，保持在原版发行目录，最后一条命令改用新版已验证的 `centaeris` 绝对路径。仅在恢复成功并收到提示后执行原版 `./centaeris init`。

~~~bash
set -euo pipefail
read -rp 'Absolute recovery point path: ' BACKUP
read -rp 'Recorded manifest SHA-256: ' DIGEST
[[ $BACKUP == /* && ${BACKUP##*/} == "$DIGEST" && $DIGEST =~ ^[0-9a-f]{64}$ ]]
[[ $(sha256sum "$BACKUP/manifest.json") == "$DIGEST  $BACKUP/manifest.json" ]]
./centaeris restore "$BACKUP"
~~~

Restore retains the installation ID and records the target host and volume identities. Save the reported location of displaced data. Start the matching version and repeat the upgrade checks before opening traffic.

恢复保留安装标识，重新记录目标宿主和卷的身份信息。记下被替换数据的保留路径。启动匹配的版本，完成升级流程中的业务复核后再开放访问。

### Troubleshooting · 排查故障

| Symptom / 情况 | Action / 操作 |
| --- | --- |
| `doctor` fails / 宿主检查失败 | Correct the reported prerequisite before retrying. 根据提示补齐宿主条件，再运行检查。 |
| `init` stops / 初始化中断 | For processor errors, check the image, Docker resource limits and PostgreSQL. Repeat the original `init` command, including `--local` if selected, from the original directory with the same bundle, daemon, volumes and secrets. 保留原包、Docker 实例、卷和密钥，在原目录按原选项重试。若文档处理器注册失败，检查文档镜像、Docker 资源限制和 PostgreSQL。 |
| No response after creating the administrator / 创建后未收到响应 | Reload and sign in if setup completed. The installer cannot reset an account. 刷新页面，若已完成请直接登录。安装器不能重置账号。 |
| Later starts / 日常启动 | Use the original Compose files and `up -d` in the instance directory. 在实例目录使用原 Compose 文件启动，无需提供初始管理员密码。 |
| Conflicting state / 实例状态冲突 | Stop and restore a matching backup. Never use `docker compose down --volumes` for recovery. 停止操作，成组恢复匹配的备份。禁止删卷重试。 |

The [RustFS CLI v0.1.40](https://github.com/rustfs/cli/releases/tag/v0.1.40) ships with Apache and MIT notices under `host/`. 随包附带的 RustFS CLI 许可证位于 `host/`，详见对应源码包。
