"""Cloudflare Tunnel：把 bridge 以固定域名暴露到公网。

人工步骤只有两个：
  1. 安装 cloudflared（gta tunnel install）
  2. 浏览器登录授权（gta tunnel login）
其余（建隧道、绑 DNS、写配置、装 systemd、启动）全部自动。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

from .context import Config, config_path, invoking_user, require_root
from .system import run, systemctl_system

CFG_DIR = Path("/etc/gemini-task-agent/tunnel")
CF_CONFIG = Path("/etc/cloudflared/config.yml")
UNIT = Path("/etc/systemd/system/cloudflared.service")
BRIDGE_UNIT = "gemini-task-bridge"


def cloudflared() -> str | None:
    return shutil.which("cloudflared")


def cert_path() -> Path:
    return Path(invoking_user().pw_dir) / ".cloudflared/cert.pem"


def as_user(*args: str) -> subprocess.CompletedProcess:
    user = invoking_user().pw_name
    return run(["sudo", "-u", user, *args])


def tunnel_list() -> list[dict]:
    cf = cloudflared()
    if not cf:
        return []
    for args in (["--output", "json"], ["-o", "json"]):
        res = as_user(cf, "tunnel", "list", *args)
        if res.ok and res.out.strip().startswith("["):
            try:
                return json.loads(res.out)
            except json.JSONDecodeError:
                pass
    return []


def find_tunnel(name: str) -> dict | None:
    for t in tunnel_list():
        if t.get("name") == name:
            return t
    return None


def write_config(cfg: Config, tunnel_id: str, creds: Path, hostname: str) -> None:
    CFG_DIR.mkdir(parents=True, exist_ok=True)
    target = CFG_DIR / f"{tunnel_id}.json"
    if creds.is_file():
        shutil.copyfile(creds, target)
        target.chmod(0o600)

    CF_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    CF_CONFIG.write_text(
        f"tunnel: {tunnel_id}\n"
        f"credentials-file: {target}\n\n"
        "ingress:\n"
        f"  - hostname: {hostname}\n"
        f"    service: http://{cfg.bridge_host}:{cfg.bridge_port}\n"
        "  - service: http_status:404\n"
    )
    CF_CONFIG.chmod(0o644)


def write_unit() -> None:
    cf = cloudflared() or "/usr/bin/cloudflared"
    text = (
        "[Unit]\n"
        "Description=Cloudflare Tunnel for gemini-task-agent\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart={cf} --no-autoupdate --config {CF_CONFIG} tunnel run\n"
        "Restart=always\n"
        "RestartSec=2\n\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )
    if UNIT.is_file() and UNIT.read_text() == text:
        return
    UNIT.write_text(text)


def persist(cfg: Config, name: str, hostname: str, tunnel_id: str) -> None:
    """把隧道信息写进配置文件（保留其他字段）。"""
    values = {
        "tunnel_name": name,
        "tunnel_hostname": hostname,
        "tunnel_id": tunnel_id,
    }
    path = config_path()
    lines = []
    seen = set()
    if path.is_file():
        for line in path.read_text().splitlines():
            key = line.split("=", 1)[0].strip()
            if key in values:
                lines.append(f'{key} = "{values[key]}"')
                seen.add(key)
            else:
                lines.append(line)
    for k, v in values.items():
        if k not in seen:
            lines.append(f'{k} = "{v}"')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")


# ------------------------------------------------------------------ commands


def cmd_tunnel(cfg: Config, args) -> int:
    action = args.action
    if action == "install":
        return _install(cfg, args)
    if action == "login":
        return _login(cfg, args)
    if action == "setup":
        return _setup(cfg, args)
    if action == "status":
        return _status(cfg, args)
    if action == "uninstall":
        return _uninstall(cfg, args)
    raise SystemExit(f"未知动作: {action}")


def _install(cfg: Config, args) -> int:
    require_root("gta tunnel install")
    if cloudflared():
        print(f"cloudflared 已安装: {cloudflared()}")
        return 0

    proxy = args.proxy or ""
    apt = ["apt-get"]
    if proxy:
        apt = ["apt-get", "-o", f"Acquire::http::Proxy={proxy}", "-o", f"Acquire::https::Proxy={proxy}"]

    run(["install", "-d", "-m", "0755", "/usr/share/keyrings"])
    curl = ["curl", "-fsSL"]
    if proxy:
        curl = ["curl", "-x", proxy, "-fsSL"]
    key = subprocess.run(
        [*curl, "https://pkg.cloudflare.com/cloudflare-main.gpg"],
        capture_output=True,
    )
    if key.returncode != 0:
        print("下载 Cloudflare GPG key 失败", file=sys.stderr)
        return 1
    gpg = subprocess.run(["gpg", "--dearmor", "-o", "/usr/share/keyrings/cloudflare-main.gpg"], input=key.stdout)
    if gpg.returncode != 0:
        return 1

    Path("/etc/apt/sources.list.d/cloudflared.list").write_text(
        "deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared any main\n"
    )
    res = run([*apt, "update"])
    if not res.ok:
        print(res.err)
        return 1
    res = run([*apt, "install", "-y", "cloudflared"])
    if not res.ok:
        print(res.err)
        return 1
    print("cloudflared 安装完成")
    return 0


def _login(cfg: Config, args) -> int:
    cf = cloudflared()
    if not cf:
        raise SystemExit("cloudflared 未安装，先运行 gta tunnel install")
    if cert_path().is_file() and not args.force:
        print(f"已有授权证书: {cert_path()}（如需重新授权加 --force）")
        return 0
    user = invoking_user().pw_name
    print("即将以你的身份运行 cloudflared tunnel login，浏览器里选择你的域名并授权。")
    res = run(["sudo", "-u", user, cf, "tunnel", "login"])
    if res.out:
        print(res.out)
    if res.err:
        print(res.err, file=sys.stderr)
    return res.code


def _setup(cfg: Config, args) -> int:
    require_root("gta tunnel setup")
    cf = cloudflared()
    if not cf:
        raise SystemExit("cloudflared 未安装，先运行 gta tunnel install")
    if not cert_path().is_file():
        raise SystemExit(f"缺少授权证书 {cert_path()}，先运行: gta tunnel login")

    name = args.name or cfg.tunnel_name
    hostname = args.hostname
    if not hostname:
        raise SystemExit("必须指定 --hostname，例如 --hostname agent.example.com")

    tunnel = find_tunnel(name)
    if tunnel is None:
        print(f"创建隧道 {name} ...")
        res = as_user(cf, "tunnel", "create", name)
        if not res.ok:
            print(res.err, file=sys.stderr)
            return 1
        tunnel = find_tunnel(name)
        if tunnel is None:
            raise SystemExit("创建后仍未找到隧道，请检查 cloudflared 输出")
    tunnel_id = tunnel.get("id") or tunnel.get("uuid")

    print(f"绑定 DNS {hostname} -> {name} ...")
    res = as_user(cf, "tunnel", "route", "dns", name, hostname)
    if not res.ok:
        print(res.err, file=sys.stderr)
        return 1

    creds = Path(invoking_user().pw_dir) / f".cloudflared/{tunnel_id}.json"
    write_config(cfg, tunnel_id, creds, hostname)
    write_unit()
    persist(cfg, name, hostname, tunnel_id)

    systemctl_system("daemon-reload")
    systemctl_system("enable", "--now", "cloudflared")

    print("\n隧道已配置：")
    print(f"  隧道    : {name} ({tunnel_id})")
    print(f"  域名    : https://{hostname}")
    print(f"  上游    : http://{cfg.bridge_host}:{cfg.bridge_port}")
    print(f"  配置    : {CF_CONFIG}")
    print("\n验证：curl https://%s/healthz" % hostname)
    return 0


def _status(cfg: Config, args) -> int:
    cf = cloudflared()
    print(f"cloudflared : {cf or '未安装'}")
    print(f"证书        : {cert_path() if cert_path().is_file() else '未登录'}")
    if not cf:
        return 0
    tunnel = find_tunnel(cfg.tunnel_name)
    if tunnel:
        print(f"隧道        : {tunnel.get('name')} ({tunnel.get('id') or tunnel.get('uuid')})")
    else:
        print(f"隧道        : {cfg.tunnel_name} 不存在")
    print(f"配置        : {CF_CONFIG if CF_CONFIG.is_file() else '未写入'}")
    res = systemctl_system("is-active", "cloudflared")
    print(f"服务        : {res.out.strip() or 'unknown'}")
    if cfg.tunnel_hostname:
        print(f"域名        : https://{cfg.tunnel_hostname}")
    return 0


def _uninstall(cfg: Config, args) -> int:
    require_root("gta tunnel uninstall")
    systemctl_system("disable", "--now", "cloudflared")
    for p in (UNIT, CF_CONFIG):
        if p.is_file():
            p.unlink()
    systemctl_system("daemon-reload")
    print("已停止并移除 cloudflared 服务与配置（隧道本身请用 cloudflared tunnel delete 删除）")
    return 0
