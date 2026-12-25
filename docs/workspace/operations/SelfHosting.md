# Self-hosted Workspace · 自托管工作台

**Candidate validation only.** No supported public Workspace download is available yet.
The first target is a dedicated Debian 13 amd64 host. Ubuntu CI checks the source build.
A release needs separate clean-host acceptance before it appears in the README.

**当前仅供候选验收。** 首个验证目标为 Debian 13 amd64 专机，尚未开放正式下载。Ubuntu CI 通过不能替代 Debian 真机验收。默认仅支持在可信本机浏览器或通过 SSH 转发使用 HTTP，无需域名和证书。

Until setup is complete, anyone who can access the installation page can create the first administrator. Use a dedicated host. Restrict local access and SSH forwarding to the installer until the administrator signs in.

首次设置完成前，能访问安装页面的人都可以创建首位管理员。请使用专用宿主机，在管理员登录前仅允许安装人员访问本机和 SSH 转发端口。

## Before downloading · 宿主准备

- Use a clean Debian 13 amd64 machine with systemd, util-linux, coreutils, xfsprogs, Docker Engine 28 or later and the Docker Compose plugin. Use the local system daemon, its standard socket and an explicit protected `/run/docker` exec-root. Reserve loopback port 6767. Do not reuse an existing Centaeris deployment.
- The actual Docker data root must be on XFS with ftype=1, reflink=1 and enforced project quotas (pquota). Use the classic overlay2 driver. [Newer Docker installations can default to the containerd image store](https://docs.docker.com/engine/storage/containerd/). Seeing overlayfs fails this contract. Use a properly provisioned host. The installer never formats a disk, moves Docker state or changes daemon settings.
- Enable cgroup v2, CPU and memory PSI. Register a complete [gVisor release](https://gvisor.dev/docs/user_guide/install/) in a root-protected directory with runsc, its shim and gvisor-bin companions. Use an absolute runtime path, `--overlay2=none` exactly once and `--in-sandbox-cgroup=v2`. CI exercises systrap. See [the storage and runtime contract](Deployment.md).
- Plan for the PostgreSQL database, Redis broker, versioned RustFS objects, documents, images and concurrent workspaces. The default sandbox budgets are 4 GiB RAM, two CPUs and 4 GiB writable space per sandbox. The 12 GiB global memory budget is not a host sizing recommendation.
- Use a trusted workstation with Cosign, jq and SHA-256 utilities for package verification. The host needs network access to the pinned registries and your selected model provider. No checkout or language build toolchain is needed.

宿主必须预先具备 systemd、Docker Compose 插件、classic overlay2、XFS 项目配额强制执行和 reflink、完整注册的 runsc、cgroup v2 及 CPU 和内存 PSI。安装器拒绝不合格存储与陌生实例。请为数据库、版本化对象、资料和任务同时预留空间。请勿在生产主机试装。

## Verify one version · 核验版本

For a staged branch or main build, follow [candidate acceptance](Candidate.md) in the selected revision. 分支候选请按对应提交中的 `docs/workspace/operations/Candidate.md` 验签并准备 GHCR 只读访问。

After promotion, obtain the archive, `release.json`, `release.sigstore.json` and `centaeris-source.zip` from the same product release. Copy the approved version and full commit from its release notes independently. The following commands apply to a main build only.

以下命令仅适用于已获准发布、镜像可取的主线版本。在可信电脑上设置预期的产品标签和完整提交，先验签，再验证包与对应源码。不要执行未验证的安装程序。

~~~bash
set -eu
: "${VERSION:?Set the approved workspace-v product tag}"
: "${REVISION:?Set the approved 40-character source SHA}"
cosign verify-blob --bundle release.sigstore.json \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity https://github.com/EchoTrigger/centaeris/.github/workflows/release-product.yml@refs/heads/main \
  release.json
jq -e --arg v "$VERSION" --arg r "$REVISION" \
  '.version == $v and .revision == $r and .platform == "linux/amd64"' release.json
jq -r '.sha256 | to_entries[] | "\(.value)  \(.key)"' release.json | sha256sum --check
~~~

Transfer the verified archive over a trusted channel. Recheck its digest at the destination. In a clean root shell, use a new protected directory and an unrecorded interactive terminal. Keep this directory for the lifetime of the instance.

~~~bash
set -eu
umask 077
mkdir -m 0700 /opt/centaeris-workspace
tar --no-same-owner --same-permissions -xzf "centaeris-$VERSION-linux-amd64.tar.gz" -C /opt/centaeris-workspace
cd /opt/centaeris-workspace/centaeris
./centaeris doctor
./centaeris init
docker compose up -d
docker compose ps --all
~~~

`doctor` reads host configuration. Review the plan shown by `init` before consenting. It writes a protected .env, records instance identity in /etc/centaeris, pulls by digest and runs bounded quota and reflink probes. It installs HostSupervisor, a static execution helper, a systemd unit and a private runtime directory rule. It prepares the database, migrations, indexes and a versioned bucket with an independent service identity. Before the first login, a one-off task probes the document image in the configured sandbox and verifies its registration in PostgreSQL. If this fails, check the document image, runsc and database, then rerun `./centaeris init` in the same directory.

`doctor` 只读检查宿主。确认 `init` 的操作清单后，它会生成配置和独立密钥、验证配额、安装原生宿主组件并准备数据层。首次登录前，一次性任务会在隔离环境中探测文档处理镜像，并核验写入 PostgreSQL 的处理规格。若失败，请检查文档镜像、runsc 和数据库后，在原目录重新运行 `./centaeris init`。短任务 api-init、workspace-general 和 document-processor 应成功退出，常驻服务应运行。安装页可用时，业务仍处于关闭状态。

## First login · Web 首登

Open http://localhost:6767 in a trusted browser. For a remote server, run this on the browser machine after checking the SSH host identity. Keep the tunnel open.

~~~sh
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:6767:127.0.0.1:6767 user@server
~~~

Enter the administrator email and password, then confirm the password. Sign in after creation. Configure a model in Settings, upload a PDF, open a cited passage and run a sandbox task. Never expose the plain HTTP endpoint to the LAN. Keep DEBUG off. SSO and email password reset are disabled for this local path.

在浏览器打开上述 localhost 地址。远程服务器先在浏览器所在电脑建立 SSH 转发。填写管理员邮箱、密码和确认密码，创建管理员及默认工作区，再登录并配置模型。不要在公网或局域网开放明文端口。检查 PDF 引用对应的文件、页码和高亮，运行一次隔离任务，重启后复查数据及权限。

## Recovery · 恢复

- Retry interrupted setup from the same directory with the original bundle, daemon, volumes and secrets. Once installation commits, the installer cannot reset an account. If the browser lost the response, reload and sign in.
- Retain the original .env, protected host configuration and instance records. Back up PostgreSQL, the exact object versions, application volumes and keys together. Use `docker compose up -d` for subsequent starts. Never use `down --volumes` as recovery. For conflicting state, stop and restore a matching set. There is no upgrade or existing-instance adoption path in this installer.

失败后在同一目录使用原包重试。安装成功后入口关闭，日常启动不需要原管理员密码。配置、卷或数据库身份冲突时，停止并成组恢复。禁止删卷重试。

The bundled RustFS CLI v0.1.40 is distributed with its Apache and MIT notices under host/. See [RustFS CLI](https://github.com/rustfs/cli/releases/tag/v0.1.40) and the corresponding source archive for licensing details.
