# MCP 模式

同一个 8081 端口、同一套 Ed25519 签名，与 REST bridge 二选一：

```bash
sudo .venv/bin/gta run --mode mcp       # 切 MCP 并重启服务（端点为 <BASE>/mcp）
sudo .venv/bin/gta run --mode bridge    # 切回 REST 反代
sudo .venv/bin/gta run                  # 不带参数：按配置中的 service_mode 启动
.venv/bin/gta status                    # 显示当前 mode=
```

模式写在 `/etc/gemini-task-agent/config.toml` 的 `service_mode`，重启后保持。
隧道（Cloudflare / Tailscale Funnel）不用改，上游仍是 `127.0.0.1:8081`。

## 鉴权（和 REST 完全同一套）

每个 JSON-RPC POST 都要带签名头，规范串中 PATH 固定为 `/mcp`：

```text
canonical = POST "\n" "/mcp" "\n" TIMESTAMP "\n" NONCE "\n" HEX(SHA256(body))
headers: X-Client-Id, X-Timestamp, X-Nonce, X-Sig(base64)
```

验签通过后，`X-Client-Id` 所属的环境就是本次会话唯一能操作的环境；
工具参数里不传 env，跨环境调用会被拒绝。时间戳窗口 ±300 秒，nonce 一次性。

这意味着：标准 MCP 客户端如果不支持动态签名，需要外加一个签名层，
或直接用脚本发手工 JSON-RPC（见下方示例）。`initialize` / `tools/list`
同样需要签名，未签名返回 401。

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

## 调用示例（手工 JSON-RPC，手写签名）

```python
import base64, hashlib, json, secrets, time
from pathlib import Path
import httpx
from cryptography.hazmat.primitives import serialization

BASE, ENV, KEY_ID = "{{BASE_URL}}", "{{ENV}}", "{{KEY_ID}}"
_priv = serialization.load_pem_private_key((Path.home() / ".gta/key.pem").read_bytes(), None)

def call(method, params=None, req_id=1):
    payload = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        payload["params"] = params
    body = json.dumps(payload).encode()
    ts, nonce = str(int(time.time())), secrets.token_hex(16)
    msg = f"POST\n/mcp\n{ts}\n{nonce}\n{hashlib.sha256(body).hexdigest()}".encode()
    headers = {"X-Client-Id": KEY_ID, "X-Timestamp": ts, "X-Nonce": nonce,
               "X-Sig": base64.b64encode(_priv.sign(msg)).decode(),
               "Content-Type": "application/json"}
    r = httpx.post(BASE + "/mcp", content=body, headers=headers, timeout=180)
    return r.json()

print(call("initialize", {"protocolVersion": "2025-03-26"}))
print(call("tools/list"))
res = call("tools/call", {"name": "exec_sync", "arguments": {"command": "nvidia-smi --query-gpu=name --format=csv,noheader"}})
```

`tools/call` 的结果在 `result.content[]`：文本类工具是一段 JSON 文本；
`image_view` 是 `{"type": "image", "data": <base64>, "mimeType": "image/png"}`。

## 图片工作流

```text
exec_sync: 起 sway（见 docs/REMOTE_AI_SKILL.md §5）→ grim /tmp/shot.png
image_view(path="/tmp/shot.png")   → 直接看到截图
```

## 与 REST 模式的区别

- MCP 模式下 `/e/<env>/...` 的 REST 反代**不存在**，只有 `/mcp` 与 `/healthz`；
- 任务状态存在 bridge 的 SQLite（`jobs.db`）里，服务重启后 exec 类任务仍可按
  `job_id` 查 execd 侧状态，传输类任务以重启时的状态为准；
- 两套模式共用同一批环境、key 与隧道配置，切换不需要重新发密钥。
