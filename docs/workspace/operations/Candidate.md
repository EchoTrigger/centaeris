# Workspace 候选真机验收

适用于干净的 Debian 13 amd64 专机。4 核 16 GiB 是本次测试规格。先核对
[宿主要求](SelfHosting.md#before-downloading--宿主准备)，确认本机 Docker 支持
`runc` 和 cgroup v2。缺少条件时停止，不修改现有存储或接管已有实例。
验收分为三个独立步骤。暂存成功只说明 CI 能读取镜像。

## 1. 在可信工作站核验并传输

使用 Bash、gh、jq、Python 3.11+、Cosign 3.1.5 和 OpenSSH。
登录有 Actions 读取权限的 gh。先独立核实 SSH 别名 `ecs-centaeris` 指向验收主机，
已核对主机指纹并以 root 登录。以下命令在新目录中运行。
从已审阅的提交和 Workspace Release 运行页分别取得完整 SHA 和运行编号。
对于主线候选，分支填写 main。不要从待验证的清单推断预期身份。

```bash
set -euo pipefail
umask 077
REPO=EchoTrigger/centaeris
read -rp 'Reviewed branch: ' BRANCH
VERSION=workspace-v0.1.0
read -rp 'Run ID: ' RUN
read -rp 'Reviewed commit SHA: ' SHA
[[ $RUN =~ ^[0-9]+$ && $SHA =~ ^[0-9a-f]{40}$ ]]
gh api "repos/$REPO/actions/runs/$RUN" | jq -e --arg r "$SHA" --arg b "$BRANCH" '
  .head_sha==$r and .head_branch==$b and .event=="workflow_dispatch" and
  .path==".github/workflows/release-workspace.yml" and .conclusion=="success"'
mkdir "candidate-$RUN"
cd "candidate-$RUN"
gh run download "$RUN" -R "$REPO" -n "centaeris-workspace-$SHA" -D assets
gh api -H 'Accept: application/vnd.github.raw+json' \
  "repos/$REPO/contents/scripts/workspace/distribution/verify.py?ref=$SHA" > verify.py
python3 -I verify.py assets "$REPO" "refs/heads/$BRANCH" "$SHA" "$RUN" "$VERSION"
cd assets
bundle="centaeris-$VERSION-linux-amd64.tar.gz"
sha256sum "$bundle" | tee SHA256SUMS
jq -r '.images[],.upstream[]' release.json
ssh -o StrictHostKeyChecking=yes ecs-centaeris 'mkdir -m 0700 /root/centaeris-candidate'
scp -o StrictHostKeyChecking=yes "$bundle" SHA256SUMS ecs-centaeris:/root/centaeris-candidate/
```

保留原始文件、运行编号、分支、提交、六个 digest 和验证器输出的清单 SHA-256。
核验失败时停止。无需把源码 ZIP、工作站凭据或构建工具复制到宿主。

## 2. 在验收主机安装

通过 `ssh -t ecs-centaeris` 在私密的 root Bash 会话中操作。不要录屏、开启
shell 跟踪。以下步骤仅供首次安装。首次执行 `init` 前选定是否启用本地工具。

```bash
set -euo pipefail
umask 077
cd /root/centaeris-candidate
sha256sum -c SHA256SUMS
mkdir -m 0700 /opt/centaeris-workspace
tar --no-same-owner --same-permissions -xzf centaeris-workspace-v0.1.0-linux-amd64.tar.gz -C /opt/centaeris-workspace
cd /opt/centaeris-workspace/centaeris
./centaeris doctor
```

[GHCR 新包默认私有](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry)。
私有包使用对四个包都有读取权限的账号和短期 classic PAT，仅授予
`read:packages`。安装器使用本地系统 Docker 和 /root。确认没有现有登录配置，
在同一会话中执行以下登录命令。若全部镜像可匿名读取，跳过此段。

```bash
test ! -e /root/.docker/config.json
unset DOCKER_CONFIG DOCKER_CONTEXT DOCKER_HOST
read -rp 'GitHub username: ' GH_USER
trap 'docker logout ghcr.io >/dev/null' EXIT
docker login ghcr.io -u "$GH_USER"
```

在密码提示中输入 PAT。核对 init 的变更计划后确认。安装器按 digest 拉取并
校验本地 RepoDigests。若权限不足，停止并核对包访问权限。

基础安装执行以下命令。验收本地工具时，改用[本地工具安装步骤](SelfHosting.md#optional-local-tools--可选本地工具)，然后执行 `docker compose -f compose.yaml -f docker-compose.local.yml --profile '*' config --images | sort -u`。

```bash
./centaeris init
docker compose up -d
docker compose ps --all
docker compose --profile '*' config --images | sort -u
```

将输出与工作站的六个引用一一比对。私有包会话结束时退出登录并撤销临时 PAT。
需要重新拉取时重新授权。失败重试保留原目录、配置和卷，参见
[恢复步骤](SelfHosting.md#recovery--恢复)。不要重新解包覆盖实例。

在工作站另开终端并保持隧道。若本机 6767 已占用，先在独立的浏览器主机上验收，
不要停止已有实例或公开监听端口。

```bash
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:6767:127.0.0.1:6767 ecs-centaeris
```

确认 init 已输出文档处理器规格摘要。打开 http://localhost:6767 ，验证首登前业务被拒绝。填写邮箱、密码并确认密码，创建管理员
及默认工作区，确认重放失败。登录并配置模型后立即上传 PDF，首次提交不等待也不重试，核对回答中的引用可打开
原文件、页码和高亮。验证跨用户访问被拒绝。已启用本地工具时，运行真实本地任务并核对任务清理。
经授权重启服务和宿主后复核账号、配置、模型凭据可用性、文件、引用和任务状态。
逐项记录结果和失败恢复方式，排除令牌、密码及业务数据。

## 3. 单独批准发布

仅当 main 候选在上述主机通过验收后，验收人记录已核实的清单 SHA-256。
按[发布流程](../../development/ReleaseProcess.md)另行审批。分支结果不能继承。
若提交、运行编号、清单或任一镜像变化，重新验收。没有发布批准时停在此处。
