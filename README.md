# gemini-task-agent

给云端 AI（Gemini Task 模式的远程电脑）一条受控的本地执行通道：

- 云端只有 80/443 出网，本地跑一个 rootless Podman 长效容器；
- 容器经 `bridge`（验签 + 反代）+ Cloudflare Tunnel 以固定/随机 HTTPS 地址暴露；
- 容器有 NVIDIA GPU、sway 无头图形环境（GPU EGL 渲染）；
- 一个「环境」= 一个长效容器 + 一组 Ed25519 公钥 + 一个本地回环端口；
- 平台只提供执行与文件接口，截图/输入等图形操作由 AI 在容器内自己用
  `grim` / `wlrctl` / `xdotool` 完成，不预置 Computer Use 接口。

实测环境：Pop!_OS 24.04 (noble)、NVIDIA GTX 1650 / 驱动 580.173.02、
Podman 4.9.3 rootless + CDI GPU 透传；本地与公网隧道端到端签名调用均已验证
（含 `nvidia-smi`、sway 无头 + `grim` 截图 + `wlrctl` 输入）。

## 快速开始

```bash
# 1. CLI 本地环境（editable 即可，CLI 不是常驻服务）
python3 -m venv .venv
.venv/bin/pip install -e '.[bridge]'

# 2. 一次性配置宿主（建 agentdev 账户、配本地控制套接字、装 CDI 补丁、构建镜像、装 user 服务）
sudo .venv/bin/gta setup

# 3. 建环境（免 sudo；生成 Ed25519 密钥对，私钥只写调用者家目录 0600）
.venv/bin/gta new enva

# 4. 启动 bridge（免 sudo；顺带启动所有启用的环境）
.venv/bin/gta run

# 5. 公网入口（二选一）
sudo .venv/bin/gta tunnel install                 # 无域名：随机 trycloudflare 地址
sudo .venv/bin/gta tunnel quick                   # 输出 https://xxxx.trycloudflare.com
# 或
sudo .venv/bin/gta tunnel login                   # 有域名：浏览器授权
sudo .venv/bin/gta tunnel setup --hostname agent.example.com

# 6. 查看状态
.venv/bin/gta status
```

把 `gta new` 输出的私钥文件复制到 Task VM（如 `~/.gta/key.pem`，`chmod 600`），
不要打印、不要提交到仓库。签名协议与调用示例见 [docs/CLIENT.md](docs/CLIENT.md)。

> 构建慢可加速：`sudo .venv/bin/gta setup --apt-mirror http://mirrors.tuna.tsinghua.edu.cn/ubuntu`
> 或 `--build-proxy http://127.0.0.1:7892`。注意 tuna 必须用 http（TUN 的 TLS 证书在容器内不被信任）。

## 命令参考

| 命令 | 说明 | 需要 root |
|---|---|---|
| `gta setup [--skip-image] [--rebuild-image] [--force-venv] [--editable] [--build-proxy URL] [--apt-mirror URL] [--ctl-user USER] [--no-restart] [--dry-run]` | 幂等配置宿主：`agentdev` 账户、linger、subuid、家目录收口、特权组收口、状态目录与 `ctl` ACL、配置文件、CDI 补丁、DRM 节点 udev 规则、bridge venv、`agentdev` user systemd（`bridge` 与 `gta-ctl.socket`）、构建镜像（在线环境不想中断可用 `--no-restart`） | 是 |
| `gta new <name> [--image IMG] [--project DIR] [--cpus N] [--memory SIZE] [--pids N] [--render-node PATH] [--no-start] [--dry-run]` | 新建环境：通过本地控制套接字由 `agentdev` 分配回环端口（44801+）、生成 execd 令牌、渲染 Quadlet 并启动；私钥只在调用者家目录落盘。同名重跑为幂等补启动 | 否 |
| `gta list [--json]` | 列出环境（状态、端口、GPU、有效 key 数） | 否 |
| `gta edit <name> [--image/--cpus/--memory/--pids/--render-node/--device ...] [--enable\|--disable] [--regenerate-key] [--revoke-key KEY_ID]` | 修改环境属性并重启；轮换/吊销 key；签发/吊销 MCP OAuth client | 否 |
| `gta run [--bridge-only] [--mode bridge\|mcp\|both]` | 启动服务（默认顺带启动所有启用环境）；`--mode` 在 REST bridge 与 MCP 服务之间切换（写入 `state_dir/runtime.toml` 并重启） | 否 |
| `gta status` | bridge 状态、安装版本漂移提示、隧道状态、每个环境的状态/端口/key 数 | 否 |
| `gta stop [--envs]` | 停止 bridge（`--envs` 连环境容器一起停） | 否 |
| `gta upgrade [--repo DIR] [--no-restart]` | 把当前仓库增量发布到系统 venv（复制安装）并重启 bridge；改依赖时改用 `setup --force-venv` | 是 |
| `gta tunnel install [--proxy URL]` | 下载安装 cloudflared（GitHub Release 的 deb） | 是 |
| `gta tunnel login [--force]` | 浏览器登录授权域名（仅固定域名模式需要） | 否 |
| `gta tunnel setup --hostname DOMAIN [--name NAME]` | 建 Named Tunnel、绑 DNS、写配置、装 systemd 并启动 | 是 |
| `gta tunnel quick` | 无域名模式：`*.trycloudflare.com` 随机地址（重启会变，`status` 显示当前值） | 是 |
| `gta tunnel status` | cloudflared、证书、两种隧道服务与当前地址 | 否 |
| `gta tunnel uninstall` | 停服务并删除本地配置（隧道本身用 `cloudflared tunnel delete` 删） | 是 |
| `gta tunnel ts-install [--proxy URL]` | 安装 Tailscale（官方 apt 源）并启动 `tailscaled` | 是 |
| `gta tunnel ts-up [--hostname NAME]` | 登录 Tailscale（终端打印授权链接，浏览器完成；`--accept-dns=false`） | 是 |
| `gta tunnel ts-serve [--port N]` | 开启 Tailscale Funnel：`https://<节点>.<tailnet>.ts.net` → 本机 bridge | 是 |

### 服务模式（bridge / mcp / both）

同一个 8081 端口、同一条隧道，三种模式切换（写进配置，重启用后保持）：

| 模式 | REST (`/e/<env>/...`) | MCP (`/mcp` + `/oauth/*`) | 认证 |
|---|---|---|---|
| `bridge`（默认） | ✅ | ❌ | REST: Ed25519 签名 |
| `mcp` | ❌ | ✅ | MCP: OAuth Bearer |
| `both` | ✅ | ✅ | 各走各的，互不影响 |

```bash
.venv/bin/gta run --mode both   # 两者同时在线（推荐）
.venv/bin/gta run --mode mcp    # 只开 MCP
.venv/bin/gta run --mode bridge # 只开 REST
.venv/bin/gta status                 # 查看当前 mode=
```

MCP 模式工具：`exec_sync/async`、`job_status/list/kill`、`file_upload/download`（同步+异步）、`file_result`、`image_view`；认证走 MCP 原生 OAuth 2.1（`gta edit <env> --mcp-client` 签发 client_id/client_secret，换 Bearer token 后标准 MCP 客户端可直连），与 REST 的 Ed25519 签名互不通用，详见 [docs/MCP.md](docs/MCP.md)。

Cloudflare 拦截异常时可用 Tailscale Funnel 替代：远程 AI 无需登录任何 VPN，
直接用 `https://<节点>.ts.net` 作为 BASE_URL；地址固定（不随重启变化），
但 Funnel 是公开入口，唯一门禁仍是 Ed25519 签名。

全局：`gta --config PATH <cmd>`，或环境变量 `GTA_CONFIG` / `GTA_STATE_DIR` / `GTA_VENV`。

## 日常维护

改代码后只需增量发布，不要手改 `/opt/gemini-task-agent/venv` 里的副本：

```bash
# 改 src/ 下代码
sudo .venv/bin/gta upgrade
.venv/bin/gta status     # 出现「源码已改动但尚未 upgrade」说明还没发布
```

改了 `pyproject.toml` 的依赖（新增第三方包）时：

```bash
sudo .venv/bin/gta setup --force-venv
```

换镜像时：`sudo gta setup --rebuild-image`；改单个环境资源：`gta edit <name> --cpus 4 --memory 8g`。

## 云端调用

见 [docs/CLIENT.md](docs/CLIENT.md)：Ed25519 请求签名（规范串、时间戳窗口、
nonce 去重）、经 bridge 反代的 execd 接口（同步/后台命令、增量日志 cursor）、
以及在容器内自管 sway 图形环境（截图、虚拟输入）的完整示例。

## 架构

```
Gemini Task VM（只有 80/443）
  client.py + Ed25519 私钥（0600，仅引用不打印）
      │ HTTPS 签名请求
Cloudflare Tunnel（固定域名或 trycloudflare 随机地址）
      │
bridge（FastAPI，只绑 127.0.0.1:8081，agentdev 运行）
  验签 → 路径 /e/<env>/ 路由 → 注入 execd token → 反代
      │ 127.0.0.1:<env_port>
agentdev 的 rootless Podman 长效容器（Quadlet + linger 开机自启）
  execd(PID1) + 工具链 + GPU(CDI) + sway headless(EGL)
  持久卷：项目目录(projects/<env>)、缓存卷
```

## 安全边界

- 容器内 root 在宿主只是专用账户 `agentdev`（无 sudo、无 docker 组），但注意
  本机真实用户若在 docker/sudo 组，其权限与 root 等价——隔离必须落到专用账户；
- 只有首次 `gta setup`（以及安装系统隧道包或 `upgrade` `/opt` venv）需要 root；日常
  `new` / `edit` / `run` / `stop` / `status` / `list` 通过 `agentdev` 的 `systemd --user`
  socket 激活控制通道（`gta-ctl.socket`）通信，服务端以目录 ACL + 内核 `SO_PEERCRED`
  校验调用者 UID，全程无需 `sudo`；
- 只挂载该环境的项目目录与缓存卷，不挂家目录、`docker.sock`、ssh-agent；
- `bridge` 运行在 `agentdev` 的 `systemd --user` 中且只绑回环，公网入口只经隧道；防线是 Ed25519 签名 + ±300s 时间戳 + nonce 去重；
- 私钥永不进控制通道与状态目录（调用者本地直接写 0600 私钥，state 里只有公钥与 token 哈希），`list` / `status` 可非 root 运行；
- GPU 透传不是隔离边界：内核/驱动漏洞仍可越界，显存无 cgroup 上限（靠框架级限制）；
- 出网默认放行，内网段拦截仍是待决项（见 docs/DEVELOPMENT.md §13）。

## 故障排查

| 症状 | 原因与处理 |
|---|---|
| `Failed to connect to bus: 找不到介质` | `sudo` 清环境变量。用 `sudo -u agentdev VAR=value cmd` 形式传参（代码已处理）；同时确保 `user@<uid>.service` 已启动（`setup` 会启动） |
| `unresolvable CDI devices nvidia.com/gpu=all` | CDI 规范版本与 podman 4.9 不符。`setup` 的补丁脚本自动降级（删 `additionalGids`/`gid`、`cdiVersion: 0.7.0→0.5.0`）并由 path unit 在驱动升级后重打 |
| `unsupported key 'Memory' in group 'Container'` | podman 4.9 的 Quadlet 不支持；内存限制必须走 `PodmanArgs=--memory=`（模板已处理，回归测试覆盖） |
| `Unit ... transient or generated` | Quadlet 生成的单元不能 `enable`；自启靠 `[Install] WantedBy`，启动只需 `daemon-reload + start` |
| execd 401 `invalid or missing header X-EXECD-ACCESS-TOKEN` | bridge 注入 token 与 verifier 不匹配。先 `sudo gta upgrade`（含注入逻辑），再 `gta new <env>`（重算 verifier 为 `sha256(plain)` 并 **restart** 容器） |
| sway `Failed to open '/dev/dri/renderD129': Permission denied` | `agentdev` 不在宿主 DRM 节点 ACL 内。跑 `setup`（udev 规则把节点设 0666）或手动 `chmod 666 /dev/dri/renderD* /dev/dri/card*` |
| 容器状态显示 `unknown` | 控制套接字 `gta-ctl.socket` 未启动或当前用户未被 `--ctl-user` 授权。运行一次 `sudo gta setup` 后即可免 sudo 实时查询 |
| `源码已改动但尚未 upgrade` | 改了仓库但没发布：`sudo gta upgrade` |

## 开发

```bash
.venv/bin/python -m pytest -q          # 10 个测试：签名、bridge 反代/重放、token verifier、Quadlet 模板校验
podman build --network=host -t localhost/agent-dev:latest image/
```

## 文档

- [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) — 完整设计（背景、架构、安全、里程碑）
- [docs/BOOTSTRAP.md](docs/BOOTSTRAP.md) — 手工部署/排障细节（推荐路径以 README 为准）
- [docs/CLIENT.md](docs/CLIENT.md) — 云端签名与调用、图形环境示例
- [docs/REMOTE_AI_SKILL.md](docs/REMOTE_AI_SKILL.md) — 给远程 AI 的操作手册（命令/文件/图片/图形全套接口，含可直接运行的 client.py）
- [docs/MCP.md](docs/MCP.md) — MCP 模式：工具清单、签名方式与调用示例
