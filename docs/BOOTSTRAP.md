> 推荐路径：装好 CLI 后直接 `sudo .venv/bin/gta setup`，§1–§4 会全部自动完成
> （含以 agentdev 身份构建镜像）。下面的手工步骤仅用于排障或理解内部行为。

# 部署与验收（BOOTSTRAP）

目标：在本机建立 `agentdev` 专用账户，跑一个 rootless Podman 长效容器，容器内有
GPU、有 sway 无头图形环境、有 execd 执行接口。平台不提供截图/输入 API ——
这些由 agent 在容器内自行调用 `grim` / `wlrctl` / `xdotool` 完成。

已验证的环境事实（2026-12-11）：

- GPU：NVIDIA GeForce GTX 1650 / 驱动 580.173.02 / CUDA 13.0 运行时可用
- rootless Podman 4.9.3 + CDI 冲突已修复（见 §2）
- `EGL vendor: NVIDIA`，`GRIM` 截图与 `wlrctl` 虚拟输入均实测通过

---

## 1. 建立专用账户并收口

```bash
sudo useradd -m -s /bin/bash agentdev
sudo loginctl enable-linger agentdev

# rootless 需要 subuid/subgid
grep agentdev /etc/subuid /etc/subgid || {
  sudo usermod --add-subuids 100000-165535 --add-subgids 100000-165535 agentdev
}

# 掐掉 other 对家目录的遍历，防止 agentdev 读到 /home/ithea 下的 644 文件
sudo chmod 750 /home/ithea

# 明确不给 sudo、不给 docker 组
sudo deluser agentdev sudo 2>/dev/null || true
sudo deluser agentdev docker 2>/dev/null || true
```

检查：

```bash
id agentdev                     # 不应出现 sudo / docker
getent group docker            # 不应包含 agentdev
sudo -u agentdev podman info --format '{{.Host.Security.Rootless}}'   # true
```

---

## 2. 修复 CDI 版本错配（一次性，且要能自动重打）

根因：nvidia-ctk 1.20 生成 CDI 0.7.0，podman 4.9.3 只认到 0.5.0，且不认
`additionalGids` / `gid` 字段。

```bash
sudo tee /usr/local/bin/nvidia-cdi-podman-fix >/dev/null <<'EOF'
#!/bin/sh
set -eu
for f in /etc/cdi/nvidia.yaml /var/run/cdi/nvidia.yaml; do
  [ -f "$f" ] || continue
  tmp=$(mktemp)
  python3 - "$f" >"$tmp" <<'PY'
import re, sys
out, skip = [], False
for ln in open(sys.argv[1]).read().splitlines():
    if re.match(r'^\s+additionalGids:\s*$', ln):
        skip = True
        continue
    if skip:
        if re.match(r'^\s+-\s+\d+\s*$', ln):
            continue
        skip = False
    if ln.startswith('cdiVersion:'):
        out.append('cdiVersion: 0.5.0')
        continue
    if re.match(r'^\s+gid:\s*\d+\s*$', ln):
        continue
    out.append(ln)
print('\n'.join(out))
PY
  if cmp -s "$f" "$tmp"; then rm -f "$tmp"; else cat "$tmp" >"$f"; rm -f "$tmp"; fi
done
EOF
sudo chmod +x /usr/local/bin/nvidia-cdi-podman-fix

sudo tee /etc/systemd/system/nvidia-cdi-podman-fix.service >/dev/null <<'EOF'
[Unit]
Description=Patch NVIDIA CDI spec for podman 4.9
After=nvidia-cdi-refresh.service

[Service]
Type=oneshot
ExecStart=/usr/local/bin/nvidia-cdi-podman-fix
EOF

sudo tee /etc/systemd/system/nvidia-cdi-podman-fix.path >/dev/null <<'EOF'
[Unit]
Description=Re-patch NVIDIA CDI spec whenever it changes

[Path]
PathChanged=/var/run/cdi/nvidia.yaml
PathChanged=/etc/cdi/nvidia.yaml

[Install]
WantedBy=paths.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now nvidia-cdi-podman-fix.path
sudo systemctl start nvidia-cdi-podman-fix.service

grep -E "^cdiVersion" /etc/cdi/nvidia.yaml    # 应为 0.5.0
```

> rootless 下 crun 无法 mknod 设备节点，`/dev/dri` 是从宿主 bind 进来的，
> 因此 CDI 里的 `fileMode` 不生效；容器内 root 通过宿主账户的 ACL 获得访问权。
> 这就是容器必须以 root 运行（rootless 映射到 agentdev）的原因。

---

## 3. 构建镜像

```bash
cd image
podman build --network=host -t localhost/agent-dev:$(date +%Y%m%d) .
podman tag localhost/agent-dev:$(date +%Y%m%d) localhost/agent-dev:latest
```

镜像内容见 `image/Containerfile`。

---

## 4. 安装 Quadlet 长效容器

```bash
sudo -u agentdev mkdir -p /home/agentdev/{projects,.config/containers/systemd}

# 生成 execd 令牌（哈希验证器格式），把结果填进 unit 的 EXECD_ACCESS_TOKEN
python3 - <<'PY'
import hashlib, secrets, os
kid = secrets.token_hex(4)
nonce = secrets.token_hex(8)
tok = secrets.token_urlsafe(32)
print("plain:", tok)          # 给 client.py 用，只存一次
print("verifier: sha256:%s:%s:%s" % (kid, nonce, hashlib.sha256((nonce+tok).encode()).hexdigest()))
PY

sudo -u agentdev cp deploy/agent-dev.container /home/agentdev/.config/containers/systemd/
# 编辑 EXECD_ACCESS_TOKEN=...
sudo -u agentdev XDG_RUNTIME_DIR=/run/user/$(id -u agentdev) systemctl --user daemon-reload
sudo -u agentdev XDG_RUNTIME_DIR=/run/user/$(id -u agentdev) systemctl --user enable --now agent-dev
```

---

## 5. 验收

```bash
# GPU
sudo -u agentdev podman exec agent-dev nvidia-smi

# execd，200 即正常（响应体为空）
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:44772/ping

# 后台任务 + 增量日志（断连后按 cursor 续读）
TOKEN=<plain>
curl -s -X POST -H "X-EXECD-ACCESS-TOKEN: $TOKEN" \
  -d '{"command":"sleep 300; echo done","background":true}' \
  http://127.0.0.1:44772/command
```

图形环境（agent 自己会这么写，这里只是验收）：

```bash
sudo -u agentdev podman exec agent-dev bash -c '
export XDG_RUNTIME_DIR=/run/xdg
printf "output HEADLESS-1 resolution 1280x720\n" > /tmp/sway.conf
sway --unsupported-gpu -c /tmp/sway.conf -d >/tmp/sway.log 2>&1 &
sleep 5
export WAYLAND_DISPLAY=wayland-1
export SWAYSOCK=$(ls $XDG_RUNTIME_DIR/sway-ipc.*.sock | head -1)
grim /tmp/shot.png && ls -l /tmp/shot.png
wlrctl pointer move 640 360
'
```

期望：`/tmp/shot.png` 生成成功，日志中出现 `EGL vendor: NVIDIA`。

---

## 6. 后续

- bridge（FastAPI，绑 127.0.0.1）负责验签与反代 `127.0.0.1:44772`；
- Cloudflare Named Tunnel 暴露 bridge；
- `client.py` + Skill 放进 Gemini Task VM。

安全边界（必须保持）：

- 容器不挂 `/home/ithea`、`/dat`、`docker.sock`、ssh-agent socket；
- 容器内 root 在宿主只是 `agentdev`；
- GPU 透传不是隔离边界，kernel/驱动逃逸仍可越界；
- 显存无 cgroup 限制，靠 bridge 排队与框架级上限。


---

## 7. 公网入口（Cloudflare Tunnel）

两种模式，按有没有域名选：

### A. 无域名：随机地址（最快）

```bash
sudo .venv/bin/gta tunnel install --proxy http://127.0.0.1:7892
sudo .venv/bin/gta tunnel quick
```

会输出 `https://xxxx.trycloudflare.com`，并写入配置文件。
注意：服务重启后地址会变，用 `gta tunnel status` 查看当前值。
这种方式不需要登录、不需要域名，适合先跑通链路。

### B. 有域名：固定地址

需要人工做两件事，其余由 CLI 完成。

```bash
# 1) 安装 cloudflared（外网源，建议走下载代理）
sudo .venv/bin/gta tunnel install --proxy http://127.0.0.1:7892

# 2) 浏览器登录，选择托管在 Cloudflare 的域名
#    会打印一个 URL，在桌面浏览器里打开并授权
.venv/bin/gta tunnel login

# 3) 建隧道、绑 DNS、写配置、装并启动 systemd 服务
sudo .venv/bin/gta tunnel setup --hostname agent.example.com
```

验证：

```bash
curl https://agent.example.com/healthz     # {"ok":true}
.venv/bin/gta status                       # tunnel 一行应显示 active
```

要求：该域名必须已经把 NS 托管在 Cloudflare，否则 `tunnel route dns` 会失败。

安全提示：隧道一旦建立，bridge 就在公网可达。唯一门禁是 Ed25519 请求签名；
如需再加一层，可在 Cloudflare 侧为这个 hostname 配置 Access Service Token
（与本项目的签名是叠加关系，不冲突）。

卸载：

```bash
sudo .venv/bin/gta tunnel uninstall     # 停服务、删本地配置
cloudflared tunnel delete gta           # 删除隧道本身（谨慎）
```


---

## 8. 备选公网入口：Tailscale Funnel

当 Cloudflare Tunnel 出现拦截异常时，用 Tailscale Funnel 替代（公网 HTTPS、
固定 `*.ts.net` 地址，远程 AI 不需要登录 VPN）：

```bash
sudo .venv/bin/gta tunnel ts-install --proxy http://127.0.0.1:7892
sudo .venv/bin/gta tunnel ts-up        # 浏览器打开终端打印的授权链接完成登录
sudo .venv/bin/gta tunnel ts-serve     # 输出 https://<节点>.<tailnet>.ts.net
curl https://<节点>.<tailnet>.ts.net/healthz
```

注意：Funnel 首次开启可能要求在 Tailscale 管理台为节点启用 HTTPS 与 Funnel 属性；
`--accept-dns=false` 表示不会改写宿主机 DNS。
