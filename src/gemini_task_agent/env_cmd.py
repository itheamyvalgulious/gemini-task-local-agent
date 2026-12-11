"""环境管理：new / list / edit。"""

from __future__ import annotations

import hashlib
import os
import pwd
import secrets
import shutil
import sys
import time
from importlib import resources
from pathlib import Path

from . import keys
from .context import Config, invoking_user, require_root
from .state import Environment, Key, allocate_port, list_envs, now
from .system import as_agent, container_state, systemctl_user


def render_unit(env: Environment, token: str, install: bool = True) -> str:
    tmpl = resources.files("gemini_task_agent").joinpath("templates/agent-dev.container").read_text()
    text = tmpl % {
        "name": env.name,
        "image": env.image,
        "container": env.container,
        "port": env.port,
        "project_dir": env.project_dir,
        "device": env.devices[0] if env.devices else "nvidia.com/gpu=all",
        "render_node": env.render_node,
        "token": token,
        "pids": env.pids,
        "memory": env.memory,
        "cpus": env.cpus,
    }
    if not install:
        # 去掉 [Install] 段，Quadlet 就不会生成 default.target.wants 链接（即不随机自启）
        text = text.split("[Install]")[0].rstrip() + "\n"
    return text


def _agent_home(cfg: Config) -> Path:
    try:
        return Path(pwd.getpwnam(cfg.agent_user).pw_dir)
    except KeyError:  # dry-run 时账户可能尚未创建
        return Path("/home") / cfg.agent_user


def _unit_path(cfg: Config, name: str) -> Path:
    return _agent_home(cfg) / ".config/containers/systemd" / f"{name}.container"


def _token_path(cfg: Config, name: str) -> Path:
    """execd 访问令牌：只存哈希 + 明文放 agentdev 私有目录（bridge 读取）。"""
    return cfg.envs_dir / name / "token"


def generate_token(cfg: Config, name: str) -> str:
    """生成 execd 令牌验证器，返回明文（只此一次展示）。"""
    kid = secrets.token_hex(4)
    nonce = secrets.token_hex(8)
    plain = secrets.token_urlsafe(32)
    # execd 只认 sha256(plain)；kid/nonce 仅作标识，不参与哈希（已对照 execd router.go 核实）
    verifier = f"sha256:{kid}:{nonce}:{hashlib.sha256(plain.encode()).hexdigest()}"
    d = cfg.envs_dir / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "token.verifier").write_text(verifier + "\n")
    (d / "token.verifier").chmod(0o640)
    plain_file = d / "token"
    plain_file.write_text(plain + "\n")
    plain_file.chmod(0o640)
    return verifier


def fix_token_verifier(cfg: Config, name: str) -> str:
    """用已存明文 token 重算 verifier（修正旧版本 nonce+plain 的错误公式）。

    不更换明文 token，因此 bridge 与容器重启后仍然匹配。
    返回正确的 verifier 字符串。
    """
    d = cfg.envs_dir / name
    plain_file = d / "token"
    verifier_file = d / "token.verifier"
    if not plain_file.is_file():
        raise SystemExit(f"缺少 execd token 文件: {plain_file}，删除环境目录后重建")
    plain = plain_file.read_text().strip()

    kid, nonce = secrets.token_hex(4), secrets.token_hex(8)
    if verifier_file.is_file():
        parts = verifier_file.read_text().strip().split(":")
        if len(parts) == 4 and parts[1] and parts[2]:
            kid, nonce = parts[1], parts[2]

    verifier = f"sha256:{kid}:{nonce}:{hashlib.sha256(plain.encode()).hexdigest()}"
    verifier_file.write_text(verifier + "\n")
    verifier_file.chmod(0o644)
    return verifier


def ensure_token_perms(cfg: Config, name: str) -> None:
    """bridge 以 agent_user 运行，需要能读 token；verifier 只给 systemd 读取。"""
    pw = pwd.getpwnam(cfg.agent_user)
    d = cfg.envs_dir / name
    try:
        shutil.chown(d, user=pw.pw_name, group=pw.pw_gid)
    except Exception:
        pass
    for fname, mode in (("token", 0o640), ("token.verifier", 0o644)):
        f = d / fname
        if f.is_file():
            shutil.chown(f, user=pw.pw_name, group=pw.pw_gid)
            f.chmod(mode)


def _chown_agent(cfg: Config, path: Path) -> None:
    pw = pwd.getpwnam(cfg.agent_user)
    shutil.chown(path, user=pw.pw_name, group=pw.pw_gid)


def _write_unit(cfg: Config, env: Environment, verifier: str, install: bool = True) -> Path:
    p = _unit_path(cfg, env.name)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(render_unit(env, verifier, install=install))
    p.chmod(0o644)
    _chown_agent(cfg, p.parent)
    _chown_agent(cfg, p)
    return p


def start_env(cfg: Config, name: str) -> None:
    # Quadlet 生成的是 generated unit，不能 enable；自启动由 [Install] WantedBy 通过
    # generator 生成的 default.target.wants 链接完成，这里只需 daemon-reload + start。
    systemctl_user(cfg, "daemon-reload", check=True)
    systemctl_user(cfg, "start", name, check=True)


def restart_env(cfg: Config, name: str) -> None:
    """unit 文件变了（token verifier / 资源 / 设备）时必须 restart。

    daemon-reload 只更新定义，已经在跑的 execd 还揣着旧的
    EXECD_ACCESS_TOKEN，start 对运行中的 unit 是无操作。
    """
    systemctl_user(cfg, "daemon-reload", check=True)
    systemctl_user(cfg, "restart", name, check=True)


def stop_env(cfg: Config, name: str, disable: bool = False) -> None:
    systemctl_user(cfg, "stop", name)
    # disable 由调用方重写 unit（去掉 [Install]）+ daemon-reload 完成


# ---------------------------------------------------------------- new


def cmd_new(cfg: Config, args) -> int:
    if not args.dry_run:
        require_root("gta new")

    from .system import as_agent

    if not args.dry_run and not as_agent(cfg, ["podman", "image", "exists", cfg.image]).ok:
        raise SystemExit(
            f"镜像 {cfg.image} 在 {cfg.agent_user} 的 rootless 存储里不存在。\n"
            "先运行：sudo .venv/bin/gta setup   （或 setup --rebuild-image）"
        )

    if Environment.path(cfg, args.name).exists():
        env = Environment.load(cfg, args.name)
        print(f"环境已存在: {env.name}（端口 {env.port}，key: {', '.join(k.id for k in env.active_keys) or '无'}）")
        if not args.no_start:
            if (cfg.envs_dir / env.name / "token").is_file():
                verifier = fix_token_verifier(cfg, env.name)
                ensure_token_perms(cfg, env.name)
                _write_unit(cfg, env, verifier)
                restart_env(cfg, env.name)
                print("已确保服务启动；需要新私钥请用: sudo gta edit %s --regenerate-key" % env.name)
        return 0

    user = invoking_user()
    env = Environment(
        name=args.name,
        enabled=True,
        image=args.image or cfg.image,
        container=f"gta-{args.name}",
        port=allocate_port(cfg),
        project_dir=args.project or f"{_agent_home(cfg)}/projects/{args.name}",
        cpus=args.cpus or cfg.cpus,
        memory=args.memory or cfg.memory,
        pids=args.pids or cfg.pids,
        devices=list(cfg.devices),
        render_node=args.render_node or cfg.render_node,
        created_at=now(),
    )

    priv, pub = keys.new_keypair()
    kid = keys.key_id(pub, env.name)
    env.keys.append(Key(id=kid, public_key=pub, created_at=env.created_at))

    priv_path = Path(user.pw_dir) / ".config/gemini-task-agent/keys" / f"{kid}.pem"

    if args.dry_run:
        print(render_unit(env, "DRY-RUN-TOKEN"))
        print(keys.pretty_key_report(env.name, kid, priv_path, pub))
        return 0

    # 项目目录
    project = Path(env.project_dir)
    project.mkdir(parents=True, exist_ok=True)
    _chown_agent(cfg, project)

    # 密钥：先写私钥（调用者 0600），再落环境配置
    keys.write_private(priv_path, priv)
    shutil.chown(priv_path, user=user.pw_name, group=user.pw_gid)
    priv_path.chmod(0o600)

    env.save(cfg)
    verifier = generate_token(cfg, env.name)
    ensure_token_perms(cfg, env.name)
    _write_unit(cfg, env, verifier)

    if not args.no_start:
        start_env(cfg, env.name)

    print(keys.pretty_key_report(env.name, kid, priv_path, pub))
    return 0


# ---------------------------------------------------------------- list


def cmd_list(cfg: Config, args) -> int:
    envs = list_envs(cfg)
    if args.json:
        import json

        print(json.dumps([{**e.__dict__, "state": container_state(cfg, e.container)} for e in envs], ensure_ascii=False, default=str))
        return 0
    if not envs:
        print("（没有环境）")
        return 0
    print(f"{'NAME':<20} {'STATE':<10} {'PORT':<7} {'GPU':<8} {'KEYS':<5} IMAGE")
    for e in envs:
        state = container_state(cfg, e.container) if e.enabled else "disabled"
        print(
            f"{e.name:<20} {state:<10} {e.port:<7} "
            f"{'yes' if e.devices else 'no':<8} {len(e.active_keys):<5} {e.image}"
        )
    return 0


# ---------------------------------------------------------------- edit


def cmd_edit(cfg: Config, args) -> int:
    require_root("gta edit")
    try:
        env = Environment.load(cfg, args.name)
    except KeyError:
        raise SystemExit(f"环境不存在: {args.name}")

    changed = False
    restart = False
    handled = False

    if args.image:
        env.image, changed = args.image, True
    if args.cpus:
        env.cpus, changed = args.cpus, True
    if args.memory:
        env.memory, changed = args.memory, True
    if args.pids:
        env.pids, changed = args.pids, True
    if args.render_node:
        env.render_node, changed = args.render_node, True
    if args.device:
        env.devices, changed = list(args.device), True

    if args.enable is not None:
        env.enabled = args.enable
        changed = True
        if not args.enable:
            stop_env(cfg, env.name, disable=True)
            _write_unit(cfg, env, fix_token_verifier(cfg, env.name), install=False)
            systemctl_user(cfg, "daemon-reload")
        else:
            start_env(cfg, env.name)

    if getattr(args, "mcp_client", False):
        from .bridge import oauth as _oauth

        cid, secret = _oauth.create_client(cfg, env.name)
        import json as _json

        print(_json.dumps({
            "env": env.name,
            "client_id": cid,
            "client_secret": secret,
            "token_endpoint": "POST /oauth/token (grant_type=client_credentials)",
            "usage": "在 MCP 客户端填入 client_id/client_secret 即可（OAuth 2.1）；secret 只显示这一次",
        }, ensure_ascii=False, indent=2))
        handled = True

    if getattr(args, "revoke_mcp_client", ""):
        from .bridge import oauth as _oauth

        if not _oauth.revoke_client(cfg, args.revoke_mcp_client):
            raise SystemExit(f"找不到 MCP client: {args.revoke_mcp_client}")
        print(f"已吊销 MCP client {args.revoke_mcp_client}（其 token 立即失效）")
        handled = True

    if args.regenerate_key:
        # 吊销全部旧 key，生成新 key
        for k in env.keys:
            k.enabled = False
        priv, pub = keys.new_keypair()
        kid = keys.key_id(pub, env.name)
        env.keys.append(Key(id=kid, public_key=pub, created_at=now()))
        user = invoking_user()
        priv_path = Path(user.pw_dir) / ".config/gemini-task-agent/keys" / f"{kid}.pem"
        keys.write_private(priv_path, priv)
        shutil.chown(priv_path, user=user.pw_name, group=user.pw_gid)
        print(keys.pretty_key_report(env.name, kid, priv_path, pub))
        changed = True

    if args.revoke_key:
        found = False
        for k in env.keys:
            if k.id == args.revoke_key:
                k.enabled, found = False, True
        if not found:
            raise SystemExit(f"找不到 key: {args.revoke_key}")
        changed = True

    if not changed:
        if not handled:
            print("没有改动。")
        return 0

    env.save(cfg)
    verifier = fix_token_verifier(cfg, env.name)
    ensure_token_perms(cfg, env.name)
    _write_unit(cfg, env, verifier, install=env.enabled)
    if env.enabled:
        restart = True
    if restart:
        systemctl_user(cfg, "daemon-reload")
        systemctl_user(cfg, "restart", env.name)
    print(f"已更新环境 {env.name}")
    return 0
