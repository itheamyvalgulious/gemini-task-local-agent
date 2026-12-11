"""run / status / stop：管理 bridge 后台服务与环境容器。"""

from __future__ import annotations

from .context import Config
from .state import list_envs
from .system import container_state, systemctl_system, systemctl_user

BRIDGE = "gemini-task-bridge"


def bridge_active() -> bool:
    res = systemctl_system("is-active", BRIDGE)
    return res.ok and res.out.strip() == "active"


def cmd_run(cfg: Config, args) -> int:
    mode = getattr(args, "mode", "") or ""
    # 先起所有启用的环境（幂等）
    if not args.bridge_only:
        for env in list_envs(cfg):
            if env.enabled:
                systemctl_user(cfg, "start", env.name)
    labels = {
        "bridge": ("bridge", ""),
        "mcp": ("MCP 服务", "/mcp（REST 关闭）"),
        "both": ("bridge + MCP 服务", "REST(/e/<env>/) + /mcp 同时在线"),
    }
    if mode:
        from .tunnel import persist

        persist(cfg, service_mode=mode)
        res = systemctl_system("restart", BRIDGE)
        label, endpoint = labels[mode]
    else:
        res = systemctl_system("start", BRIDGE)
        label, endpoint = labels.get(cfg.service_mode, labels["bridge"])
    if not res.ok:
        print(res.err.strip())
        return 1
    suffix = f"（{endpoint}）" if endpoint else ""
    print(f"{label} 已启动（模式 {mode or cfg.service_mode}）: "
          f"http://{cfg.bridge_host}:{cfg.bridge_port}{suffix}")
    return 0


def cmd_stop(cfg: Config, args) -> int:
    systemctl_system("stop", BRIDGE)
    if args.envs:
        for env in list_envs(cfg):
            systemctl_user(cfg, "stop", env.name)
    print("bridge 已停止" + ("，环境容器也已停止" if args.envs else ""))
    return 0


def cmd_status(cfg: Config, args) -> int:
    from .upgrade import drift

    info = drift(cfg)
    print(f"bridge : {'running' if bridge_active() else 'stopped'}  "
          f"http://{cfg.bridge_host}:{cfg.bridge_port}  mode={cfg.service_mode}")
    print(
        f"version: installed={info['installed'] or '-'} built={info['built'] or '-'} "
        f"source={info['source'] or '-'} git={info['git'] or '-'}"
    )
    if info["stale"]:
        print("⚠ 源码已改动但尚未 upgrade，运行：sudo gta upgrade")
    from . import __version__

    if info["installed"] and info["installed"] != __version__:
        print(f"⚠ 安装版本 {info['installed']} 与当前仓库 {__version__} 不一致")
    try:
        from . import tunnel

        cf = tunnel.cloudflared()
        if tunnel.tailscale_bin() and tunnel.funnel_active():
            print(f"tunnel : tailscale-funnel  {tunnel.ts_url()}")
        elif not cf:
            print("tunnel : 未安装")
        else:
            quick = systemctl_system("is-active", "cloudflared-quick").out.strip()
            named = systemctl_system("is-active", "cloudflared").out.strip()
            if quick == "active":
                print(f"tunnel : quick  https://{tunnel.quick_url() or '(获取中)'}")
            elif named == "active":
                print(f"tunnel : named  https://{cfg.tunnel_hostname}")
            else:
                print("tunnel : 未运行  （gta tunnel quick 或 gta tunnel setup --hostname <域名>）")
    except Exception:
        pass

    envs = list_envs(cfg)
    if not envs:
        print("envs   : （无）")
        return 0
    print(f"{'ENV':<20} {'STATE':<10} {'PORT':<7} {'KEYS':<5} PROJECT")
    for env in envs:
        state = container_state(cfg, env.container) if env.enabled else "disabled"
        print(f"{env.name:<20} {state:<10} {env.port:<7} {len(env.active_keys):<5} {env.project_dir}")
    return 0
