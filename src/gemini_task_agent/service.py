"""run / status / stop：管理 bridge 后台服务与环境容器。"""

from __future__ import annotations

import os
from pathlib import Path

from . import ctl
from .context import Config, agent_pw, save_runtime
from .state import list_envs
from .system import containers_state, systemctl_system, systemctl_user

BRIDGE = "gemini-task-bridge"
LEGACY_BRIDGE_UNIT = Path(f"/etc/systemd/system/{BRIDGE}.service")


def _running_as_agent(cfg: Config) -> bool:
    pw = agent_pw(cfg)
    return pw is not None and os.geteuid() == pw.pw_uid


def _legacy_bridge_active() -> bool:
    return LEGACY_BRIDGE_UNIT.is_file() and systemctl_system("is-active", BRIDGE).out.strip() == "active"


def bridge_status_local(cfg: Config) -> dict:
    res = systemctl_user(cfg, "is-active", f"{BRIDGE}.service")
    state = res.out.strip() or "inactive"
    if res.ok and state == "active":
        return {"active": True, "state": "active", "mode": cfg.service_mode, "legacy": False}
    if _legacy_bridge_active():
        return {"active": True, "state": "active", "mode": cfg.service_mode, "legacy": True}
    return {"active": False, "state": state, "mode": cfg.service_mode, "legacy": False}


def bridge_start_local(cfg: Config, *, envs: bool = True, mode: str = "") -> dict:
    if _legacy_bridge_active():
        if envs:
            for env in list_envs(cfg):
                if env.enabled:
                    systemctl_user(cfg, "start", env.name)
        if mode:
            raise RuntimeError("bridge 仍以旧版系统服务运行，免 sudo 切换模式需在环境空闲后执行一次：sudo gta setup")
        return {"active": True, "mode": cfg.service_mode, "legacy": True}

    if envs:
        for env in list_envs(cfg):
            if env.enabled:
                systemctl_user(cfg, "start", env.name)
    if mode:
        save_runtime(cfg, service_mode=mode)
        systemctl_user(cfg, "restart", f"{BRIDGE}.service", check=True)
    else:
        systemctl_user(cfg, "start", f"{BRIDGE}.service", check=True)
    return {"active": True, "mode": mode or cfg.service_mode, "legacy": False}


def bridge_stop_local(cfg: Config, *, envs: bool = False) -> dict:
    if _legacy_bridge_active():
        raise RuntimeError("bridge 仍以旧版系统服务运行，免 sudo 停止需在环境空闲后执行一次：sudo gta setup")
    systemctl_user(cfg, "stop", f"{BRIDGE}.service")
    if envs:
        for env in list_envs(cfg):
            systemctl_user(cfg, "stop", env.name)
    return {"stopped": True}


def bridge_active(cfg: Config | None = None) -> bool:
    if cfg is not None:
        if _running_as_agent(cfg):
            return bool(bridge_status_local(cfg).get("active"))
        if (info := ctl.try_call(cfg, "bridge_status")) is not None:
            return bool(info.get("active"))
    res = systemctl_system("is-active", BRIDGE)
    return res.ok and res.out.strip() == "active"


def cmd_run(cfg: Config, args) -> int:
    mode = getattr(args, "mode", "") or ""
    envs = not args.bridge_only

    if _running_as_agent(cfg):
        res = bridge_start_local(cfg, envs=envs, mode=mode)
    elif os.geteuid() == 0 and not ctl.socket_available(cfg) and LEGACY_BRIDGE_UNIT.is_file():
        if envs:
            for env in list_envs(cfg):
                if env.enabled:
                    systemctl_user(cfg, "start", env.name)
        if mode:
            save_runtime(cfg, service_mode=mode)
            sys_res = systemctl_system("restart", BRIDGE)
        else:
            sys_res = systemctl_system("start", BRIDGE)
        if not sys_res.ok:
            print(sys_res.err.strip())
            return 1
        res = {"active": True, "mode": mode or cfg.service_mode}
    elif os.geteuid() == 0 and not ctl.socket_available(cfg):
        res = bridge_start_local(cfg, envs=envs, mode=mode)
    else:
        res = ctl.call(cfg, "bridge_start", {"envs": envs, "mode": mode})

    labels = {
        "bridge": ("bridge", ""),
        "mcp": ("MCP 服务", "/mcp（REST 关闭）"),
        "both": ("bridge + MCP 服务", "REST(/e/<env>/) + /mcp 同时在线"),
    }
    active_mode = res.get("mode") or mode or cfg.service_mode
    label, endpoint = labels.get(active_mode, labels["bridge"])
    suffix = f"（{endpoint}）" if endpoint else ""
    print(f"{label} 已启动（模式 {active_mode}）: "
          f"http://{cfg.bridge_host}:{cfg.bridge_port}{suffix}")
    return 0


def cmd_stop(cfg: Config, args) -> int:
    envs = bool(args.envs)
    if _running_as_agent(cfg):
        bridge_stop_local(cfg, envs=envs)
    elif os.geteuid() == 0 and not ctl.socket_available(cfg) and LEGACY_BRIDGE_UNIT.is_file():
        systemctl_system("stop", BRIDGE)
        if envs:
            for env in list_envs(cfg):
                systemctl_user(cfg, "stop", env.name)
    elif os.geteuid() == 0 and not ctl.socket_available(cfg):
        bridge_stop_local(cfg, envs=envs)
    else:
        ctl.call(cfg, "bridge_stop", {"envs": envs})
    print("bridge 已停止" + ("，环境容器也已停止" if envs else ""))
    return 0


def cmd_status(cfg: Config, args) -> int:
    from .upgrade import drift

    info = drift(cfg)
    b_info = bridge_status_local(cfg) if _running_as_agent(cfg) else ctl.try_call(cfg, "bridge_status")
    ctl_missing = b_info is None and not _running_as_agent(cfg) and not ctl.socket_available(cfg)
    if b_info is not None:
        running = bool(b_info.get("active"))
        mode = b_info.get("mode") or cfg.service_mode
    else:
        running = systemctl_system("is-active", BRIDGE).out.strip() == "active"
        mode = cfg.service_mode

    print(f"bridge : {'running' if running else 'stopped'}  "
          f"http://{cfg.bridge_host}:{cfg.bridge_port}  mode={mode}")
    print(
        f"version: installed={info['installed'] or '-'} built={info['built'] or '-'} "
        f"source={info['source'] or '-'} git={info['git'] or '-'}"
    )
    if info["stale"]:
        print("⚠ 源码已改动但尚未 upgrade，运行：sudo gta upgrade")
    if ctl_missing:
        print("⚠ 控制套接字未启用，请先运行一次：sudo gta setup（完成后日常命令均免 sudo）")
    if b_info is not None and b_info.get("legacy"):
        print("⚠ bridge 仍以旧版系统服务运行（未中断在用环境）；待环境空闲后运行一次 sudo gta setup 完成迁移")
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
    enabled_containers = [e.container for e in envs if e.enabled]
    states_map: dict[str, str] = {}
    if enabled_containers:
        if _running_as_agent(cfg):
            states_map = containers_state(cfg, enabled_containers)
        else:
            resp = ctl.try_call(cfg, "env_states", {"containers": enabled_containers})
            if resp and isinstance(resp.get("states"), dict):
                states_map = resp["states"]
            else:
                states_map = containers_state(cfg, enabled_containers)
    print(f"{'ENV':<20} {'STATE':<10} {'PORT':<7} {'KEYS':<5} PROJECT")
    for env in envs:
        state = states_map.get(env.container, "unknown") if env.enabled else "disabled"
        print(f"{env.name:<20} {state:<10} {env.port:<7} {len(env.active_keys):<5} {env.project_dir}")
    return 0
