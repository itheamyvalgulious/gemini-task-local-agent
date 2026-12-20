"""gta 命令行入口。"""

from __future__ import annotations

import argparse
import os
import sys

from . import __version__
from . import context
from . import ctl, env_cmd, service, setup_cmd, tunnel, upgrade


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="gta",
        description="Gemini Task 本地 GPU 沙箱：环境与 bridge 管理",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("--config", help="配置文件路径（默认 /etc/gemini-task-agent/config.toml）")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("setup", help="幂等配置宿主（需要 root）")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--editable", action="store_true", help="bridge venv 用 editable 安装（仅开发；依赖仓库路径不变）")
    s.add_argument("--force-venv", action="store_true", help="重建 /opt/gemini-task-agent/venv")
    s.add_argument("--skip-image", action="store_true", help="不构建容器镜像")
    s.add_argument("--rebuild-image", action="store_true", help="强制重新构建容器镜像")
    s.add_argument("--build-proxy", default="", help="构建时使用的 HTTP(S) 代理，如 http://127.0.0.1:7892")
    s.add_argument("--apt-mirror", default="", help="构建时替换 Ubuntu 源，如 https://mirrors.tuna.tsinghua.edu.cn/ubuntu")
    s.add_argument("--ctl-user", action="append", default=[], help="额外允许免 sudo 操作本地控制套接字的宿主用户（可重复）")
    s.add_argument("--no-restart", action="store_true", help="不停止或重启正在运行的 bridge（避免中断当前在线环境），仅配置并启用免 root 控制套接字")
    s.set_defaults(func=setup_cmd.cmd_setup)

    n = sub.add_parser("new", help="创建新环境并生成 Ed25519 密钥对")
    n.add_argument("name")
    n.add_argument("--image")
    n.add_argument("--project", help="项目目录（默认 <agent_home>/projects/<name>）")
    n.add_argument("--cpus")
    n.add_argument("--memory")
    n.add_argument("--pids", type=int)
    n.add_argument("--render-node")
    n.add_argument("--no-start", action="store_true")
    n.add_argument("--dry-run", action="store_true", help="只打印将生成的 unit 与密钥，不落盘")
    n.set_defaults(func=env_cmd.cmd_new)

    ls = sub.add_parser("list", help="列出环境")
    ls.add_argument("--json", action="store_true")
    ls.set_defaults(func=env_cmd.cmd_list)

    e = sub.add_parser("edit", help="修改环境属性")
    e.add_argument("name")
    e.add_argument("--image")
    e.add_argument("--cpus")
    e.add_argument("--memory")
    e.add_argument("--pids", type=int)
    e.add_argument("--render-node")
    e.add_argument("--device", action="append", help="可重复，替换设备列表")
    g = e.add_mutually_exclusive_group()
    g.add_argument("--enable", dest="enable", action="store_true")
    g.add_argument("--disable", dest="enable", action="store_false")
    e.set_defaults(enable=None)
    e.add_argument("--regenerate-key", action="store_true", help="吊销全部旧 key 并生成新 key（REST 签名用）")
    e.add_argument("--mcp-client", action="store_true", help="为该环境签发一对 MCP OAuth client_id/client_secret（只显示一次）")
    e.add_argument("--revoke-mcp-client", metavar="CLIENT_ID", help="吊销指定的 MCP client 及其全部 token")
    e.add_argument("--revoke-key", metavar="KEY_ID")
    e.set_defaults(func=env_cmd.cmd_edit)

    r = sub.add_parser("run", help="启动 bridge（顺带启动启用的环境）")
    r.add_argument("--bridge-only", action="store_true")
    r.add_argument("--mode", choices=["bridge", "mcp", "both"], default="",
                   help="服务模式：bridge=REST 反代，mcp=MCP 服务，both=两者同端口同时运行（写入配置并重启）")
    r.set_defaults(func=service.cmd_run)

    st = sub.add_parser("status", help="查看 bridge 与环境状态")
    st.set_defaults(func=service.cmd_status)

    up = sub.add_parser("upgrade", help="把当前仓库重新发布到系统 venv 并重启 bridge")
    up.add_argument("--repo", help="源码目录（默认本文件所在仓库）")
    up.add_argument("--no-restart", action="store_true")
    up.set_defaults(func=upgrade.cmd_upgrade)

    t = sub.add_parser("tunnel", help="Cloudflare Tunnel 管理")
    tsub = t.add_subparsers(dest="action", required=True)
    ti = tsub.add_parser("install", help="安装 cloudflared（需要 root）")
    ti.add_argument("--proxy", default="", help="apt 下载代理，如 http://127.0.0.1:7892")
    tq = tsub.add_parser("quick", help="无域名模式：启动 trycloudflare.com 随机地址（需要 root）")
    tl = tsub.add_parser("login", help="浏览器登录并授权域名（仅 named 模式需要）")
    tl.add_argument("--force", action="store_true")
    ts = tsub.add_parser("setup", help="创建隧道、绑 DNS、装服务（需要 root）")
    ts.add_argument("--hostname", required=True, help="固定域名，如 agent.example.com")
    ts.add_argument("--name", default="", help="隧道名，默认 gta")
    tsi = tsub.add_parser("ts-install", help="安装 Tailscale（需要 root）")
    tsi.add_argument("--proxy", default="", help="apt 下载代理，如 http://127.0.0.1:7892")
    tsu = tsub.add_parser("ts-up", help="登录 Tailscale（需要 root，会打印授权链接）")
    tsu.add_argument("--hostname", default="", help="节点名，默认 gemini-task-agent")
    tsu.add_argument("--proxy", default="", help="tailscaled 出站代理（不填则用配置 tunnel_proxy 或 HTTPS_PROXY 环境变量，都没有则不配代理）")
    tss = tsub.add_parser("ts-serve", help="开启 Tailscale Funnel 公开 HTTPS（需要 root）")
    tss.add_argument("--port", type=int, default=0, help="本机上游端口，默认 bridge 端口")
    tsub.add_parser("status", help="查看隧道状态")
    tsub.add_parser("uninstall", help="停止并移除服务与配置（需要 root）")
    t.set_defaults(func=tunnel.cmd_tunnel)

    sp = sub.add_parser("stop", help="停止 bridge")
    sp.add_argument("--envs", action="store_true", help="同时停止环境容器")
    sp.set_defaults(func=service.cmd_stop)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.config:
        os.environ["GTA_CONFIG"] = args.config
    cfg = context.load()
    try:
        return args.func(cfg, args)
    except ctl.CtlError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except PermissionError as exc:
        print(f"权限不足: {exc}", file=sys.stderr)
        return 1
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
