# MCP 模式

同一个 8081 端口，三种模式可切换（`service_mode` 写在配置里，重启保持）：

```bash
sudo .venv/bin/gta run --mode mcp       # 只开 MCP（端点为 <BASE>/mcp，REST 关闭）
sudo .venv/bin/gta run --mode bridge    # 只开 REST 反代（/e/<env>/...）
sudo .venv/bin/gta run --mode both      # 两者同时在线（同端口，互不影响）
sudo .venv/bin/gta run                  # 不带参数：按配置中的 service_mode 启动
.venv/bin/gta status                    # 显示当前 mode=
```

`both` 时两个接口用同一批环境与隧道：REST 路径继续用 Ed25519 签名，
`/mcp` 用 OAuth Bearer，互不干扰；`/healthz` 返回 `{"ok":true,"mode":"both"}`。

模式写在 `/etc/gemini-task-agent/config.toml` 的 `service_mode`，重启后保持。
隧道（Cloudflare / Tailscale Funnel）不用改，上游仍是 `127.0.0.1:8081`。

## 认证：OAuth 2.1（MCP 原生，不用签名）

MCP 模式**不走** REST 的 Ed25519 签名，用 MCP 规范的 OAuth：

1. 先为某个环境签发一对客户端凭据（id + key）：

   ```bash
   sudo .venv/bin/gta edit enva --mcp-client
   # 输出 {"env": "enva", "client_id": "enva-xxxx", "client_secret": "<只显示一次>", ...}
   ```

2. 换 access token，两种流程都可以：

   **A. 授权码流程（浏览器型客户端，如 Gemini）**——在 MCP 客户端里填
   server URL 与上面的 client_id/client_secret 后，客户端会把浏览器带到
   `GET /oauth/authorize` 授权页，你点「同意授权」即回调客户端，
   客户端再用授权码 + PKCE verifier + secret 向 `/oauth/token` 换
   access_token 与 refresh_token（令牌过期时自动用 refresh_token 续期，
   不需要你重新点）。元数据端点声明了这个流程：
   `/.well-known/oauth-authorization-server` 含 `authorization_endpoint`、
   `response_types_supported=["code"]` 与 `code_challenge_methods_supported=["S256","plain"]`。

   **B. client_credentials（脚本型客户端）**——拿 id+key 直接换，1 小时有效，
   过期重新换即可：

   ```bash
   curl -s -X POST https://<host>/oauth/token \
     -d grant_type=client_credentials \
     -d client_id=<client_id> -d client_secret=<client_secret>
   # {"access_token": "...", "token_type": "Bearer", "expires_in": 3600}
   ```

   也支持 HTTP Basic 形式提交 client_id/client_secret。

3. 之后所有请求带 `Authorization: Bearer <access_token>` 即可，任何标准
   MCP 客户端都可以直连（在客户端配置里填 server URL 以及上面这对
   client_id/client_secret，由客户端自动换令牌；或直接填一个现成的 access_token）。

服务端实现（`bridge/oauth.py`）：

- `GET /.well-known/oauth-protected-resource[/mcp]` —— 资源元数据（401 时通过
  `WWW-Authenticate: Bearer resource_metadata="..."` 告诉客户端来这里发现）；
- `GET /.well-known/oauth-authorization-server` —— 授权服务器元数据；
- `POST /oauth/token` —— `client_credentials` 换令牌（错的 secret 返回 `invalid_client`）；
- 每个 client 只绑定一个环境，令牌里带着这个绑定，跨环境调用不可能；
- secret 与 token 在库里都只存哈希；吊销：`sudo gta edit <env> --revoke-mcp-client <client_id>`
  会同时让该 client 的全部 token 立即失效；
- 未带/坏掉的令牌返回 401 且不泄露工具列表。

## 工具清单

| 工具 | 类型 | 说明 |
|---|---|---|
| `exec_sync` | 同步 | 执行命令（`command` 或 `argv`、`cwd`、`timeout_ms`），返回 `exit_code` + 合并输出 |
| `exec_async` | 异步 | 启动长任务，返回 `job_id` |
| `job_status` | 查询 | 命令任务：状态 + 增量输出（带 `cursor` 传 `next_cursor` 续拉）；传输任务：只看状态 |
| `job_list` | 查询 | 本环境全部任务及各自状态 |
| `job_kill` | 控制 | 终止任务：命令杀进程，传输标记取消 |
| `file_download_sync` | 同步 | 下载文件，返回 `content_base64` 与大小 |
| `file_upload_sync` | 同步 | 上传文件（`content_base64` → `path`） |
| `file_download_async` | 异步 | 后台下载，返回 `job_id`；完成后 `file_result` 取 base64 |
| `file_upload_async` | 异步 | 后台上传，返回 `job_id`；`job_status` 看状态，`file_result` 确认大小 |
| `file_result` | 查询 | 异步传输结果（下载给 base64，上传给写入字节数） |
| `image_view` | 图片 | 读取容器内图片（PNG/JPEG/GIF/WebP），以 MCP 图片内容块返回供视觉读取 |

异步任务的轮询在远程电脑本地脚本里循环（`job_status` / `file_result`），
不要逐模型回合地问。同步接口适合小文件与短命令（上限 32 MB）。

## 调用示例

```bash
# 先换 token
TOKEN=$(curl -s -X POST https://<host>/oauth/token \
  -d grant_type=client_credentials \
  -d client_id=$CLIENT_ID -d client_secret=$CLIENT_SECRET | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

# 再发 JSON-RPC（initialize / tools/list / tools/call 都一样带 Bearer）
curl -s -X POST https://<host>/mcp \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

标准 MCP 客户端配置时：server URL 填 `https://<host>/mcp`，OAuth 填上面
`gta edit --mcp-client` 给出的 client_id/client_secret（客户端会按
`/.well-known/oauth-protected-resource` 自动发现并完成换令牌）。

`tools/call` 的结果在 `result.content[]`：文本类工具是一段 JSON 文本；
`image_view` 是 `{"type": "image", "data": <base64>, "mimeType": "image/png"}`。

## 图片工作流

```text
exec_sync: 起 sway（见 docs/REMOTE_AI_SKILL.md §5）→ grim /tmp/shot.png
image_view(path="/tmp/shot.png")   → 直接看到截图
```

## 与 REST 模式的区别

- MCP 模式下 `/e/<env>/...` 的 REST 反代**不存在**，只有 `/mcp`、`/oauth/token`
  与两个 `/.well-known/*` 元数据端点（外加 `/healthz`）；
- MCP 用 OAuth Bearer，REST 用 Ed25519 签名——同一批环境两种凭据互不通用，
  MCP 客户端凭据用 `gta edit --mcp-client` 单独签发；
- 任务状态存在 bridge 的 SQLite（`jobs.db`）里，服务重启后 exec 类任务仍可按
  `job_id` 查 execd 侧状态，传输类任务以重启时的状态为准。
