# 云端调用（Task VM 侧）

> 给远程 AI 直接看的完整操作手册见 [REMOTE_AI_SKILL.md](REMOTE_AI_SKILL.md)（签名、命令、文件、图片、图形环境全套）。

`gta new <env>` 会输出：

```json
{
  "env": "proj-a",
  "key_id": "proj-a-20261211-5b5f0814",
  "private_key": "/home/you/.config/gemini-task-agent/keys/proj-a-20261211-5b5f0814.pem",
  "public_key": "..."
}
```

把 `private_key` 复制到 Task VM 的固定位置（例如 `~/.gta/key.pem`，`chmod 600`），
**不要打印、不要提交到仓库**。

## 请求签名

```
canonical = METHOD "\n" PATH "\n" TIMESTAMP "\n" NONCE "\n" HEX(SHA256(body))
headers: X-Client-Id, X-Timestamp, X-Nonce, X-Sig(base64)
```

- `PATH` 是发往 bridge 的完整路径，例如 `/e/proj-a/command`；
- 时间戳窗口 ±300 秒；
- nonce 一次性，重放会被拒。

示例（Python）：

```python
import base64, hashlib, secrets, time
from cryptography.hazmat.primitives import serialization

import os
key = serialization.load_pem_private_key(open(os.path.expanduser("~/.gta/key.pem"), "rb").read(), None)

def headers(method, path, body, key_id):
    ts, nonce = str(int(time.time())), secrets.token_hex(16)
    msg = f"{method.upper()}\n{path}\n{ts}\n{nonce}\n{hashlib.sha256(body).hexdigest()}".encode()
    return {
        "X-Client-Id": key_id,
        "X-Timestamp": ts,
        "X-Nonce": nonce,
        "X-Sig": base64.b64encode(key.sign(msg)).decode(),
        "Content-Type": "application/json",
    }
```

## execd 接口（经 bridge 反代）

```text
POST /e/<env>/command        # 执行命令；background=true 返回后台任务
GET  /e/<env>/command/<id>   # 查询状态 + 增量日志（cursor 字节偏移）
POST /e/<env>/command/<id>/interrupt
GET  /e/<env>/ping
```

长任务建议：

1. `POST /command` 带 `{"command": "...", "background": true}`；
2. 记下返回的 `command_id`；
3. 之后用 `cursor` 轮询增量输出（在 Task VM 的脚本里循环，不消耗模型步数）。

## 图形环境

平台不提供截图/输入接口，容器里自己跑：

```bash
export XDG_RUNTIME_DIR=/run/xdg
printf 'output HEADLESS-1 resolution 1280x720\n' > /tmp/sway.conf
sway --unsupported-gpu -c /tmp/sway.conf >/tmp/sway.log 2>&1 &
sleep 5
export WAYLAND_DISPLAY=wayland-1
export SWAYSOCK=$(ls $XDG_RUNTIME_DIR/sway-ipc.*.sock | head -1)

grim /tmp/shot.png                    # 截图
wlrctl pointer move 640 360           # 移动指针
wlrctl pointer click left             # 点击
wlrctl keyboard type "hello"          # 输入
```

X11 程序经 XWayland 运行，用 `xdotool` 驱动。
