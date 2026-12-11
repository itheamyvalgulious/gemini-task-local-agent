# 给远程 AI 的操作说明（Gemini Task VM 侧）

> 把这一整份文件贴进远程电脑（Gemini Task）的 Skill / 系统提示里。
> 若本地服务跑在 MCP 模式（`gta run --mode mcp`），改用 [MCP.md](MCP.md) 的
> 工具清单（同样是命令同步/异步、文件双向传输、任务轮询、图片查看，只是协议换成 JSON-RPC，且认证换成 OAuth Bearer——用 client_id/client_secret 向 /oauth/token 换令牌，不用本文件里的 Ed25519 签名）。
> 它描述的是：**你（远程 AI）如何通过一个 HTTPS 通道，操控用户本地一台
> Linux 电脑（容器）执行命令、用 GPU、跑图形程序。**
> 占位符 `{{...}}` 由用户在发给你之前填好实际值。

## 0. 你能操控的那台电脑

- 一台用户自己的 Linux 机器里的长期运行容器（Ubuntu 24.04，rootless Podman）。
- 有 **NVIDIA GTX 1650（4 GB 显存，compute 7.5）**：可跑小模型推理/小 batch 训练；
  不要用 BF16/FP8（该卡不支持），不要加载 7B 以上模型。
- 预装：git、tmux、gcc/cmake、Python（uv/pip）、Node、Go、Rust（按镜像）、
  ffmpeg、sway + grim + wlrctl + XWayland + xdotool（无头 GPU 图形环境）。
- 工作区：`/projects`（你的代码放这里，持久化）；缓存：`/cache`。
- 你只能通过下面这一个 HTTPS 通道操作它：**没有 SSH，没有 VNC，没有现成的
  截图/点击 API**——图形操作靠你自己在容器里写命令完成（见 §5）。

### 连接参数（用户填写）

```text
BASE_URL = {{如 https://forests-donations-fairly-jason.trycloudflare.com}}
ENV      = {{enva}}
KEY_ID   = {{enva-20261211-17ecce56}}
私钥位置 = ~/.gta/key.pem   （在远程电脑上，权限 600）
```

> 注意：`BASE_URL` 若是 `*.trycloudflare.com`，本地服务重启后地址会变；
> 拿到 502/超时先向用户确认当前地址（本地执行 `gta status` 可见）。

## 1. 铁律

1. **永远不要打印、复制、上传私钥文件的内容**，也不要 `cat ~/.gta/key.pem`。
   脚本只引用它做签名。私钥泄露 = 别人能冒充你操控这台电脑。
2. 每个请求必须用**新时间戳 + 新 nonce** 重新签名（nonce 一次性，重放会被拒）。
3. 长任务不要在模型回合里反复轮询：用 §3 的客户端在远程电脑本地脚本里循环等待，
   你只看最终结果。
4. 只在 `/projects` 和 `/cache` 写文件；不要试图访问宿主机路径（容器里没有）。
5. 401 = 签名/key 问题（key 被吊销、nonce 重放、时间戳超 ±300 秒）；
   404 = 环境被禁用；502 = 隧道通但本地容器没起来。先按此判断，不要乱重试。

## 2. 签名协议与客户端库

请求头：`X-Client-Id`（= KEY_ID）、`X-Timestamp`（秒）、`X-Nonce`（随机 hex）、
`X-Sig`（base64 Ed25519 签名）。签名原文：

```text
METHOD "\n" PATH "\n" TIMESTAMP "\n" NONCE "\n" HEX(SHA256(raw_body))
```

`PATH` 不含查询串（例如 `/e/enva/command`）；body 必须是发出去的原始字节。
把下面整段存为远程电脑上的 `client.py` 即可直接使用：

```python
import base64, hashlib, json, secrets, time
from pathlib import Path
import httpx
from cryptography.hazmat.primitives import serialization

BASE = "{{BASE_URL}}"
ENV = "{{ENV}}"
KEY_ID = "{{KEY_ID}}"
_priv = serialization.load_pem_private_key(
    (Path.home() / ".gta/key.pem").read_bytes(), None)

def _headers(method, path, body):
    ts, nonce = str(int(time.time())), secrets.token_hex(16)
    msg = f"{method.upper()}\n{path}\n{ts}\n{nonce}\n{hashlib.sha256(body).hexdigest()}".encode()
    return {"X-Client-Id": KEY_ID, "X-Timestamp": ts, "X-Nonce": nonce,
            "X-Sig": base64.b64encode(_priv.sign(msg)).decode(),
            "Content-Type": "application/json"}

def _req(method, path, payload=None, timeout=120):
    # 签名只算 path、不算查询串（bridge 按 url.path 验签）
    body = json.dumps(payload).encode() if payload is not None else b""
    return httpx.request(method, BASE + path,
                         content=body, headers=_headers(method, path.split("?")[0], body),
                         timeout=timeout)

def run(cmd, cwd="/projects", timeout_ms=60000):
    """同步执行一条命令，返回 (exit_code, 合并输出)。"""
    path = f"/e/{ENV}/command"
    r = _req("POST", path, {"command": cmd, "cwd": cwd,
                            "background": False, "timeout": timeout_ms}, timeout=180)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:500]}")
    out, code = [], 1
    for line in r.text.splitlines():
        line = line[6:].strip() if line.startswith("data:") else line.strip()
        if not line.startswith("{"):
            continue
        ev = json.loads(line)
        if ev.get("type") in ("stdout", "stderr"):
            out.append(ev.get("text", ""))
        elif ev.get("type") == "execution_complete":
            code = ev.get("exit_code") or 0
        elif ev.get("type") == "error":
            out.append(str(ev.get("error")))
    return code, "".join(out)

def run_async(cmd, cwd="/projects"):
    """后台执行长任务，返回 command_id。之后用 wait() 在本机轮询，不要逐回合问。"""
    path = f"/e/{ENV}/command"
    r = _req("POST", path, {"command": cmd, "cwd": cwd, "background": True})
    for line in r.text.splitlines():
        line = line[6:].strip() if line.startswith("data:") else line.strip()
        if line.startswith("{"):
            ev = json.loads(line)
            if ev.get("type") == "init":
                return ev["text"]
    raise RuntimeError(f"没拿到 command_id: {r.text[:500]}")

def _dig(obj, key):
    if isinstance(obj, dict):
        if key in obj: return obj[key]
        for v in obj.values():
            x = _dig(v, key)
            if x is not None: return x
    return None

def wait(cmd_id, poll=5.0):
    """在本机脚本里循环等长任务结束，返回 (exit_code, 全部输出)。"""
    cursor, out = 0, []
    while True:
        st = _req("GET", f"/e/{ENV}/command/status/{cmd_id}").json()
        logs = _req("GET", f"/e/{ENV}/command/{cmd_id}/logs?cursor={cursor}")
        out.append(logs.text)
        cursor = int(logs.headers.get("EXECD-COMMANDS-TAIL-CURSOR", cursor))
        if _dig(st, "running") is False:
            return _dig(st, "exit_code") or 0, "".join(out)
        time.sleep(poll)

def kill(cmd_id):
    path = f"/e/{ENV}/command"
    return _req("DELETE", f"{path}?id={cmd_id}")
```

自检（先跑这个，通了再干活）：

```python
import httpx
assert httpx.get(BASE + "/healthz", timeout=10).json() == {"ok": True}
code, out = run("nvidia-smi --query-gpu=name --format=csv,noheader")
assert code == 0 and "1650" in out, out
```

## 3. 怎么用这条通道干活

短任务（测试、构建、查文件）：用 `run()`，一条命令一次说清，cwd 默认 `/projects`。

长任务（训练、编译、下载大文件）：

```python
cid = run_async("python train.py 2>&1 | tee train.log")
code, out = wait(cid)          # 在远程电脑本地等，不要每步回来问模型
print(code); print(out[-3000:])
```

要点：

- 命令是 shell 字符串（管道、重定向、`&&` 都可用）；也可以传 `argv` 数组避免引用问题：
  `{"argv": ["python3", "-m", "pytest", "-q"]}`（二选一，优先 argv）。
- 训练建议在命令里自己落盘日志（`tee`）并写 checkpoint，失败后读日志改参数再重跑；
  显存只有 4 GB，先小 batch 验证再放大。
- 中断长任务：`kill(cid)`，或对刚启动的任务用 `timeout` 字段兜底。
- 小文件互传：用命令 + base64（`base64 -d > 文件` 写、`base64 文件` 读），大文件先想办法
  在容器内直接下载（容器可出网）而不是经通道搬运。


## 4. 文件与图片接口（全套）

执行命令之外的文件操作走同一条签名通道（路径前缀 `/e/<env>/`）。
注意：带查询串的请求，**签名只算 path、不算 query**。

下面代码已在真实服务上逐个验证过，直接粘进 `client.py` 用：

```python
def _raw(method, path, body=b"", extra_headers=None, timeout=120):
    sign_path = path.split("?")[0]
    return httpx.request(method, BASE + path, content=body,
                         headers={**_headers(method, sign_path, body),
                                  **(extra_headers or {})}, timeout=timeout)

def download(path):
    """下载本地文件原始字节（图片、模型输出、日志都用它）。"""
    r = _raw("GET", f"/e/{ENV}/files/download?path={path}")
    if r.status_code != 200:
        raise RuntimeError(f"download {path}: HTTP {r.status_code} {r.text[:300]}")
    return r.content

def read_lines(path, offset=1, limit=200):
    """按行读文本文件（适合大日志增量读）。offset/limit 是行号（从 1 起），不是字节。"""
    r = _raw("GET", f"/e/{ENV}/files/download?path={path}&offset={offset}&limit={limit}")
    return r.content.decode()

def list_dir(path, depth=1):
    r = _raw("GET", f"/e/{ENV}/directories/list?path={path}&depth={depth}")
    return r.json()

def file_info(path):
    r = _raw("GET", f"/e/{ENV}/files/info?path={path}")
    return r.json()

def remove(path):
    return _raw("DELETE", f"/e/{ENV}/files?path={path}")

def upload(dest_path, data: bytes, filename="file"):
    """上传文件。必须手工拼 multipart 再对完整字节签名（不能用 httpx 的 files=）。"""
    boundary = "----gta" + secrets.token_hex(12)
    meta = json.dumps({"path": dest_path}).encode()
    body = b"".join([
        f"--{boundary}\r\n".encode(),
        b'Content-Disposition: form-data; name="metadata"; filename="metadata.json"\r\n',
        b"Content-Type: application/json\r\n\r\n", meta, b"\r\n",
        f"--{boundary}\r\n".encode(),
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode(),
        b"Content-Type: application/octet-stream\r\n\r\n", data, b"\r\n",
        f"--{boundary}--\r\n".encode(),
    ])
    path = f"/e/{ENV}/files/upload"
    r = _raw("POST", path, body, {"Content-Type": f"multipart/form-data; boundary={boundary}"})
    if r.status_code != 200:
        raise RuntimeError(f"upload: HTTP {r.status_code} {r.text[:300]}")
    return r

# 文本文件快捷方式
def write_text(path, text):
    return upload(path, text.encode(), Path(path).name)

def read_text(path):
    return download(path).decode()
```

用法示例：

```python
write_text("/projects/demo/hello.txt", "你好\n")
print(read_text("/projects/demo/hello.txt"))
print(list_dir("/projects/demo"))
print(file_info("/projects/demo/hello.txt"))
print(read_lines("/projects/demo/hello.txt", offset=1, limit=10))
data = download("/projects/models/out.png")   # 二进制原样取回
```

图片获取走两步：先在容器里用 §5 的 `grim` 生成 PNG，再用 `download()` 把字节取回
远程电脑保存/查看。不要用 `base64` 拼命令输出传图（慢且易截断），用上面的
`download()` 直下二进制。

## 5. 图形环境（没有现成 API，自己写命令）

容器里预装了 wlroots 的 sway，跑在**无头后端 + GPU EGL** 上。典型用法：
先把 sway 拉起来（只需一次），再用 `grim` 截图、`wlrctl` 输入；截图文件用 §4 的 `download()` 取回：

```bash
export XDG_RUNTIME_DIR=/run/xdg
printf 'output HEADLESS-1 resolution 1280x720\n' > /tmp/sway.conf
WLR_BACKENDS=headless WLR_RENDERER=gles2 WLR_RENDER_DRM_DEVICE=/dev/dri/renderD129 \
  sway --unsupported-gpu -c /tmp/sway.conf -d >/tmp/sway.log 2>&1 &
sleep 5
export WAYLAND_DISPLAY=$(ls /run/xdg | grep '^wayland-[0-9]$' | head -1)
export SWAYSOCK=$(ls /run/xdg/sway-ipc.*.sock | head -1)
grep 'EGL vendor' /tmp/sway.log        # 应为 NVIDIA（确保证明在用真 GPU，不是软件渲染）

grim /tmp/shot.png                     # 截图
wlrctl pointer move 640 360            # 移指针
wlrctl pointer click left              # 点击
wlrctl keyboard type 'hello'           # 输入文本
base64 /tmp/shot.png                   # 把截图取回远程电脑看
```

- X11 程序经 XWayland 运行，用 `xdotool` 驱动（`xdotool search --name ... mousemove click`）。
- sway 只需启动一次；后续每条命令都带好上面两个 `export`（或写进项目里的脚本）。
- 分辨率固定 1280x720，避免缩放导致点偏。截图不稳定时等动画结束再截。

## 6. 出错速查

| 现象 | 含义 / 处理 |
|---|---|
| 401 且正文讲签名/nonce | 时钟差超 5 分钟、nonce 重用、body 被改（签名必须对原始字节算）、或 key 已被吊销——找用户用 `gta edit <env> --regenerate-key` 发新 key |
| 401 且正文提 `X-EXECD-ACCESS-TOKEN` | 这是本地 bridge→容器那一跳的问题，不是你的签名问题，告诉用户查本地服务 |
| 404 | 环境被禁用或名字写错（确认 `ENV`） |
| 502 / 连不上 | 隧道地址变了（trycloudflare 随机地址）或本地容器未启动——找用户确认 `gta status` 的当前隧道地址并发你 |
| 命令超时被杀 | 同步命令超过 `timeout` 会被终止；长任务改用 `run_async` + `wait` |
| GPU 看不见 / OOM | 先 `run("nvidia-smi")`；4 GB 显存，关掉占显存的残留进程（`pkill -f train.py`）再试 |
