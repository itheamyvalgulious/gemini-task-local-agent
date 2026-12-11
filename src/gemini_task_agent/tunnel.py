"""Cloudflare Tunnel：两种模式。

- 有域名：`gta tunnel setup --hostname agent.example.com` → 固定域名（Named Tunnel）
- 无域名：`gta tunnel quick` → `*.trycloudflare.com` 随机地址（重启会变）

人工步骤：安装（gta tunnel install）与浏览器登录（仅 Named 模式需要）。
"""

from __future__ import annotations

import json
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .context import Config, config_path, invoking_user, require_root, state_dir
from .system import run, systemctl_system

CFG_DIR = Path("/etc/gemini-task-agent/tunnel")
CF_CONFIG = Path("/etc/cloudflared/config.yml")
UNIT = Path("/etc/systemd/system/cloudflared.service")
QUICK_UNIT = Path("/etc/systemd/system/cloudflared-quick.service")
TAILSCALE_PROXY_CONF = Path("/etc/systemd/system/tailscaled.service.d/proxy.conf")
QUICK_METRICS = "127.0.0.1:20241"


def cloudflared() -> str | None:
    return shutil.which("cloudflared")


def cert_path() -> Path:
    return Path(invoking_user().pw_dir) / ".cloudflared/cert.pem"


def as_user(*args: str):
    return run(["sudo", "-u", invoking_user().pw_name, *args])


def quick_url_file() -> Path:
    return state_dir() / "bridge" / "quick_url.txt"


# ------------------------------------------------------------------ install


def _fetch(url: str, dest: Path, proxy: str) -> tuple[bool, str]:
    attempts = [["curl", "-fsSL", "-o", str(dest), url]]
    if proxy:
        attempts.append(["curl", "-x", proxy, "-fsSL", "-o", str(dest), url])
    else:
        attempts.append(["curl", "-x", "http://127.0.0.1:7892", "-fsSL", "-o", str(dest), url])
    err = ""
    for cmd in attempts:
        res = run(cmd)
        if res.ok:
            return True, ""
        err = res.err.strip()
    return False, err


def _install(cfg: Config, args) -> int:
    require_root("gta tunnel install")
    if cf := cloudflared():
        print(f"cloudflared 已安装: {cf}")
        return 0

    arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(platform.machine())
    if not arch:
        raise SystemExit(f"不支持的架构: {platform.machine()}")

    url = f"https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-{arch}.deb"
    dest = Path("/tmp/cloudflared.deb")
    print(f"下载 {url}")
    ok, err = _fetch(url, dest, args.proxy)
    if not ok:
        print(f"下载失败: {err}", file=sys.stderr)
        return 1

    res = run(["dpkg", "-i", str(dest)])
    if not res.ok:
        print(res.err, file=sys.stderr)
        return 1
    dest.unlink(missing_ok=True)
    print("cloudflared 安装完成")
    return 0


def _login(cfg: Config, args) -> int:
    cf = cloudflared()
    if not cf:
        raise SystemExit("cloudflared 未安装，先运行 gta tunnel install")
    if cert_path().is_file() and not args.force:
        print(f"已有授权证书: {cert_path()}（如需重新授权加 --force）")
        return 0
    print("即将以你的身份运行 cloudflared tunnel login，浏览器里选择域名并授权。")
    res = run(["sudo", "-u", invoking_user().pw_name, cf, "tunnel", "login"])
    if res.out:
        print(res.out)
    if res.err:
        print(res.err, file=sys.stderr)
    return res.code


# ------------------------------------------------------------------ named tunnel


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
    return next((t for t in tunnel_list() if t.get("name") == name), None)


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


def write_quick_unit(cfg: Config) -> None:
    cf = cloudflared() or "/usr/bin/cloudflared"
    text = (
        "[Unit]\n"
        "Description=Cloudflare Quick Tunnel for gemini-task-agent\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart={cf} --no-autoupdate --metrics {QUICK_METRICS} "
        f"tunnel --url http://{cfg.bridge_host}:{cfg.bridge_port}\n"
        "Restart=always\n"
        "RestartSec=2\n\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )
    if QUICK_UNIT.is_file() and QUICK_UNIT.read_text() == text:
        return
    QUICK_UNIT.write_text(text)


def quick_url() -> str | None:
    """从 cloudflared 的 metrics 端点读取当前随机域名。"""
    try:
        import urllib.request

        with urllib.request.urlopen(f"http://{QUICK_METRICS}/quicktunnel", timeout=2) as r:
            data = json.loads(r.read().decode())
        host = data.get("hostname")
        if host:
            f = quick_url_file()
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(host + "\n")
            return host
    except Exception:
        pass
    f = quick_url_file()
    return f.read_text().strip() if f.is_file() else None


# ------------------------------------------------------------------ tailscale

def tailscale_bin() -> str | None:
    return shutil.which("tailscale")


def dns_name_from_status(data: dict) -> str:
    """从 `tailscale status --json` 里取本节点 DNS 名（去掉尾点）。"""
    name = (data.get("Self") or {}).get("DNSName", "")
    return name.rstrip(".")


def ts_status() -> dict:
    ts = tailscale_bin()
    if not ts:
        return {}
    res = run([ts, "status", "--json"])
    if not res.ok:
        return {}
    try:
        return json.loads(res.out)
    except json.JSONDecodeError:
        return {}


def ts_url() -> str | None:
    name = dns_name_from_status(ts_status())
    host = name or quick_url()
    return f"https://{host}" if host else None


def funnel_active() -> bool:
    ts = tailscale_bin()
    if not ts:
        return False
    res = run([ts, "serve", "status", "--json"])
    if not res.ok:
        res = run([ts, "serve", "status"])
        return res.ok and "funnel" in res.out.lower()
    try:
        data = json.loads(res.out)
    except json.JSONDecodeError:
        return False
    web = json.dumps(data).lower()
    return "funnel" in web or bool(data.get("Web"))


def _resolve_proxy(cfg: Config, explicit: str) -> str:
    """代理优先级：--proxy 参数 > 配置 tunnel_proxy > HTTPS_PROXY 环境变量 > 不配。"""
    if explicit:
        persist(cfg, tunnel_proxy=explicit)
        cfg = Config(**{**cfg.__dict__, "tunnel_proxy": explicit})
        return explicit
    if cfg.tunnel_proxy:
        return cfg.tunnel_proxy
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        if os.environ.get(key):
            return os.environ[key]
    return ""


def _ensure_tailscale_proxy(proxy: str) -> bool:
    """给 tailscaled 配代理并重启守护进程（仅配置变化时）。

    顺带写入 GODEBUG=tlsmlkem=0：新版 Go 的 TLS ClientHello 含 ML-KEM
    密钥共享，某些代理/中间盒会在握手处卡死（已在本机复现并验证）。
    """
    if not proxy:
        return False
    content = (
        "[Service]\n"
        f"Environment=HTTPS_PROXY={proxy}\n"
        f"Environment=HTTP_PROXY={proxy}\n"
        "Environment=NO_PROXY=localhost,127.0.0.1,100.64.0.0/10\n"
        "Environment=GODEBUG=tlsmlkem=0\n"
    )
    if TAILSCALE_PROXY_CONF.is_file() and TAILSCALE_PROXY_CONF.read_text() == content:
        return False
    TAILSCALE_PROXY_CONF.parent.mkdir(parents=True, exist_ok=True)
    TAILSCALE_PROXY_CONF.write_text(content)
    systemctl_system("daemon-reload")
    systemctl_system("restart", "tailscaled")
    return True


def _ts_install(cfg: Config, args) -> int:
    require_root("gta tunnel ts-install")
    if tailscale_bin():
        print(f"tailscale 已安装: {tailscale_bin()}")
        return 0

    proxy = args.proxy or ""
    apt = ["apt-get"]
    if proxy:
        apt = ["apt-get", "-o", f"Acquire::http::Proxy={proxy}",
               "-o", f"Acquire::https::Proxy={proxy}"]

    run(["install", "-d", "-m", "0755", "/usr/share/keyrings"])
    key_dest = Path("/usr/share/keyrings/tailscale-archive-keyring.gpg")
    ok, err = _fetch("https://pkgs.tailscale.com/stable/ubuntu/noble.noarmor.gpg", key_dest, proxy)
    if not ok:
        print(f"下载 Tailscale GPG key 失败: {err}", file=sys.stderr)
        return 1

    Path("/etc/apt/sources.list.d/tailscale.list").write_text(
        "deb [signed-by=/usr/share/keyrings/tailscale-archive-keyring.gpg] "
        "https://pkgs.tailscale.com/stable/ubuntu noble main\n"
    )
    res = run([*apt, "update"])
    if not res.ok:
        print(res.err, file=sys.stderr)
        return 1
    res = run([*apt, "install", "-y", "tailscale"])
    if not res.ok:
        print(res.err, file=sys.stderr)
        return 1
    systemctl_system("enable", "--now", "tailscaled")
    proxy = _resolve_proxy(cfg, getattr(args, "proxy", ""))
    if proxy:
        _ensure_tailscale_proxy(proxy)
    print("tailscale 安装完成，服务 tailscaled 已启动")
    return 0


def _ts_up(cfg: Config, args) -> int:
    require_root("gta tunnel ts-up")
    ts = tailscale_bin()
    if not ts:
        raise SystemExit("tailscale 未安装，先运行 gta tunnel ts-install")
    proxy = _resolve_proxy(cfg, getattr(args, "proxy", ""))
    if _ensure_tailscale_proxy(proxy):
        print(f"已为 tailscaled 配置代理 {proxy} 并重启守护进程")
    hostname = args.hostname or "gemini-task-agent"
    print(f"正在登录 Tailscale（节点名 {hostname}）...")
    print("浏览器会打开一个授权链接；若未自动打开，把终端里打印的 URL 粘贴到浏览器完成登录。")
    # inherit=True：完全交给终端，tailscale 才能检测 TTY、打印授权链接并等待浏览器回调
    # --accept-dns=false 避免改宿主 DNS
    res = run([ts, "up", f"--hostname={hostname}", "--accept-dns=false"], inherit=True)
    if res.code != 0:
        print("tailscale up 失败，见上方输出", file=sys.stderr)
        return res.code
    url = ts_url()
    print(f"登录完成：{url or '(用 gta tunnel status 查看)'}")
    return 0


def _ts_serve(cfg: Config, args) -> int:
    require_root("gta tunnel ts-serve")
    ts = tailscale_bin()
    if not ts:
        raise SystemExit("tailscale 未安装，先运行 gta tunnel ts-install")

    status = ts_status()
    if (status.get("BackendState") or "") != "Running":
        raise SystemExit("Tailscale 还没登录，先运行: sudo gta tunnel ts-up")

    port = args.port or cfg.bridge_port
    print(f"开启 Funnel：https://<节点>.ts.net -> http://{cfg.bridge_host}:{port}")
    res = run([ts, "funnel", "--bg", str(port)], inherit=True)
    if res.code != 0:
        print("Funnel 开启失败。若提示权限/属性问题，请到 Tailscale 管理台为该节点启用 HTTPS 与 Funnel 后重试。",
              file=sys.stderr)
        return res.code

    name = dns_name_from_status(status)
    if name:
        persist(cfg, tunnel_mode="tailscale", tunnel_hostname=name)
    url = ts_url()
    print(f"\nFunnel 已就绪：{url}")
    print(f"验证：curl {url}/healthz")
    return 0


def persist(cfg: Config, **values: str) -> None:
    path = config_path()
    lines, seen = [], set()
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
    return {
        "install": _install,
        "login": _login,
        "setup": _setup,
        "quick": _quick,
        "ts-install": _ts_install,
        "ts-up": _ts_up,
        "ts-serve": _ts_serve,
        "status": _status,
        "uninstall": _uninstall,
    }[args.action](cfg, args)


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
    persist(cfg, tunnel_name=name, tunnel_hostname=hostname, tunnel_id=tunnel_id, tunnel_mode="named")

    systemctl_system("daemon-reload")
    systemctl_system("enable", "--now", "cloudflared")

    print("\n隧道已配置：")
    print(f"  模式    : named")
    print(f"  隧道    : {name} ({tunnel_id})")
    print(f"  域名    : https://{hostname}")
    print(f"  上游    : http://{cfg.bridge_host}:{cfg.bridge_port}")
    print(f"\n验证：curl https://{hostname}/healthz")
    return 0


def _quick(cfg: Config, args) -> int:
    require_root("gta tunnel quick")
    cf = cloudflared()
    if not cf:
        raise SystemExit("cloudflared 未安装，先运行 gta tunnel install")

    write_quick_unit(cfg)
    systemctl_system("daemon-reload")
    systemctl_system("enable", "--now", "cloudflared-quick")

    print("等待 Cloudflare 分配随机地址（最长 30 秒）...")
    host = None
    for _ in range(30):
        time.sleep(1)
        host = quick_url()
        if host:
            break
    if not host:
        print("还没拿到地址，稍后用 gta tunnel status 查看，或查 journalctl -u cloudflared-quick", file=sys.stderr)
        return 1

    persist(cfg, tunnel_mode="quick", tunnel_hostname=host)
    print("\n随机隧道已启动：")
    print(f"  地址    : https://{host}")
    print(f"  上游    : http://{cfg.bridge_host}:{cfg.bridge_port}")
    print("  注意    : 重启服务后地址会变化，用 gta tunnel status 查看当前值")
    return 0


def _status(cfg: Config, args) -> int:
    cf = cloudflared()
    print(f"cloudflared : {cf or '未安装'}")
    if not cf:
        return 0
    active = systemctl_system("is-active", "cloudflared").out.strip()
    quick_active = systemctl_system("is-active", "cloudflared-quick").out.strip()
    ts = tailscale_bin()
    if ts:
        data = ts_status()
        print(f"tailscale   : {data.get('BackendState') or 'unknown'}  "
              f"{ts_url() or '(未登录)'}  funnel={'on' if funnel_active() else 'off'}")
    else:
        print("tailscale   : 未安装（gta tunnel ts-install）")
    print(f"named 服务  : {active}")
    print(f"quick 服务  : {quick_active}")
    if quick_active == "active":
        print(f"quick 地址  : https://{quick_url() or '(获取中)'}")
    if active == "active":
        print(f"named 域名  : https://{cfg.tunnel_hostname}" if cfg.tunnel_hostname else "named 域名  : (未配置)")
    return 0


def _uninstall(cfg: Config, args) -> int:
    require_root("gta tunnel uninstall")
    if ts := tailscale_bin():
        run([ts, "funnel", "off"])
        run([ts, "serve", "reset"])
    for svc in ("cloudflared", "cloudflared-quick"):
        systemctl_system("disable", "--now", svc)
    for p in (UNIT, QUICK_UNIT, CF_CONFIG):
        if p.is_file():
            p.unlink()
    quick_url_file().unlink(missing_ok=True)
    systemctl_system("daemon-reload")
    print("已停止并移除 cloudflared 服务与配置")
    return 0
