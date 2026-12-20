"""环境管理：new / list / edit。"""

from __future__ import annotations

import hashlib
import json
import os
import pwd
import secrets
import shutil
from importlib import resources
from pathlib import Path

from . import ctl, keys
from .context import Config, agent_pw, invoking_user
from .state import Environment, Key, allocate_port, list_envs, now
from .system import as_agent, containers_state, ensure_agent_dir, systemctl_user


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
    pw = agent_pw(cfg) if os.geteuid() == 0 else None
    d = cfg.envs_dir / name
    if pw is not None:
        try:
            shutil.chown(d, user=pw.pw_name, group=pw.pw_gid)
        except Exception:
            pass
    for fname, mode in (("token", 0o640), ("token.verifier", 0o644)):
        f = d / fname
        if f.is_file():
            if pw is not None:
                try:
                    shutil.chown(f, user=pw.pw_name, group=pw.pw_gid)
                except Exception:
                    pass
            f.chmod(mode)


def _chown_agent(cfg: Config, path: Path) -> None:
    if os.geteuid() != 0:
        return
    if (pw := agent_pw(cfg)) is not None:
        shutil.chown(path, user=pw.pw_name, group=pw.pw_gid)


def _write_unit(cfg: Config, env: Environment, verifier: str, install: bool = True) -> Path:
    p = _unit_path(cfg, env.name)
    ensure_agent_dir(cfg, p.parent)
    p.write_text(render_unit(env, verifier, install=install))
    p.chmod(0o644)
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


def _running_as_agent(cfg: Config) -> bool:
    pw = agent_pw(cfg)
    return pw is not None and os.geteuid() == pw.pw_uid


def _env_summary(env: Environment) -> dict:
    return {
        "name": env.name,
        "enabled": env.enabled,
        "image": env.image,
        "container": env.container,
        "port": env.port,
        "project_dir": env.project_dir,
        "cpus": env.cpus,
        "memory": env.memory,
        "pids": env.pids,
        "devices": list(env.devices),
        "render_node": env.render_node,
        "created_at": env.created_at,
        "active_key_ids": [k.id for k in env.active_keys],
    }


def _write_caller_private_key(priv_path: Path, priv, user: pwd.struct_passwd) -> None:
    user_home = Path(user.pw_dir)
    created_dirs: list[Path] = []
    if os.geteuid() == 0:
        cur = priv_path.parent
        while cur != user_home and cur.is_relative_to(user_home):
            if not cur.exists():
                created_dirs.append(cur)
            cur = cur.parent
    keys.write_private(priv_path, priv)
    if os.geteuid() == 0:
        for d in reversed(created_dirs):
            if d.exists():
                shutil.chown(d, user=user.pw_name, group=user.pw_gid)
        shutil.chown(priv_path, user=user.pw_name, group=user.pw_gid)
    priv_path.chmod(0o600)


def create_env_local(
    cfg: Config,
    *,
    name: str,
    image: str = "",
    project_dir: str = "",
    cpus: str = "",
    memory: str = "",
    pids: int | None = None,
    render_node: str = "",
    key_id: str = "",
    public_key: str = "",
    created_at: str = "",
    no_start: bool = False,
) -> dict:
    """在 agent_user 上下文中创建或幂等启动环境（不写入调用者私钥）。"""
    effective_image = image or cfg.image
    if not as_agent(cfg, ["podman", "image", "exists", effective_image]).ok:
        raise SystemExit(
            f"镜像 {effective_image} 在 {cfg.agent_user} 的 rootless 存储里不存在。\n"
            "先运行：sudo .venv/bin/gta setup   （或 setup --rebuild-image）"
        )

    if Environment.path(cfg, name).exists():
        env = Environment.load(cfg, name)
        restarted = False
        if not no_start and (cfg.envs_dir / env.name / "token").is_file():
            verifier = fix_token_verifier(cfg, env.name)
            ensure_token_perms(cfg, env.name)
            _write_unit(cfg, env, verifier)
            restart_env(cfg, env.name)
            restarted = True
        return {"existed": True, "restarted": restarted, "env": _env_summary(env)}

    if not key_id or not public_key:
        raise ValueError("创建新环境必须提供 key_id 与 public_key")

    ts = created_at or now()
    env = Environment(
        name=name,
        enabled=True,
        image=effective_image,
        container=f"gta-{name}",
        port=allocate_port(cfg),
        project_dir=project_dir or f"{_agent_home(cfg)}/projects/{name}",
        cpus=cpus or cfg.cpus,
        memory=memory or cfg.memory,
        pids=pids if pids is not None else cfg.pids,
        devices=list(cfg.devices),
        render_node=render_node or cfg.render_node,
        created_at=ts,
        keys=[Key(id=key_id, public_key=public_key, created_at=ts)],
    )

    project = Path(env.project_dir)
    try:
        ensure_agent_dir(cfg, project)
        _chown_agent(cfg, project)
    except PermissionError as exc:
        raise RuntimeError(
            f"{cfg.agent_user} 无权创建或写入项目目录 {project}。\n"
            f"建议省略 --project 使用默认目录 ({_agent_home(cfg)}/projects/{name})，"
            f"或先执行：sudo setfacl -m u:{cfg.agent_user}:rwx {project}"
        ) from exc
    if os.geteuid() != 0 and not os.access(project, os.R_OK | os.W_OK | os.X_OK):
        raise RuntimeError(
            f"{cfg.agent_user} 无权读写项目目录 {project}。\n"
            f"建议省略 --project 使用默认目录 ({_agent_home(cfg)}/projects/{name})，"
            f"或先执行：sudo setfacl -m u:{cfg.agent_user}:rwx {project}"
        )

    env.save(cfg)
    verifier = generate_token(cfg, env.name)
    ensure_token_perms(cfg, env.name)
    _write_unit(cfg, env, verifier)

    if not no_start:
        start_env(cfg, env.name)

    return {"existed": False, "restarted": False, "env": _env_summary(env)}


def edit_env_local(
    cfg: Config,
    *,
    name: str,
    image: str | None = None,
    cpus: str | None = None,
    memory: str | None = None,
    pids: int | None = None,
    render_node: str | None = None,
    devices: list[str] | None = None,
    enable: bool | None = None,
    add_key: dict | None = None,
    revoke_key: str | None = None,
    create_mcp_client: bool = False,
    revoke_mcp_client: str = "",
) -> dict:
    """在 agent_user 上下文中修改环境属性、启停或密钥/MCP 客户端。"""
    try:
        env = Environment.load(cfg, name)
    except KeyError:
        raise SystemExit(f"环境不存在: {name}")

    changed = False
    handled = False
    mcp_client: dict | None = None

    if image:
        env.image, changed = image, True
    if cpus:
        env.cpus, changed = cpus, True
    if memory:
        env.memory, changed = memory, True
    if pids:
        env.pids, changed = pids, True
    if render_node:
        env.render_node, changed = render_node, True
    if devices:
        env.devices, changed = list(devices), True

    if enable is not None:
        env.enabled = enable
        changed = True
        if not enable:
            stop_env(cfg, env.name, disable=True)
            _write_unit(cfg, env, fix_token_verifier(cfg, env.name), install=False)
            systemctl_user(cfg, "daemon-reload")
        else:
            start_env(cfg, env.name)

    if create_mcp_client:
        from .bridge import oauth as _oauth

        cid, secret = _oauth.create_client(cfg, env.name)
        mcp_client = {
            "env": env.name,
            "client_id": cid,
            "client_secret": secret,
            "token_endpoint": "POST /oauth/token (grant_type=client_credentials)",
            "usage": "在 MCP 客户端填入 client_id/client_secret 即可（OAuth 2.1）；secret 只显示这一次",
        }
        handled = True

    if revoke_mcp_client:
        from .bridge import oauth as _oauth

        if not _oauth.revoke_client(cfg, revoke_mcp_client):
            raise SystemExit(f"找不到 MCP client: {revoke_mcp_client}")
        handled = True

    if add_key:
        if add_key.get("revoke_others"):
            for k in env.keys:
                k.enabled = False
        env.keys.append(
            Key(
                id=str(add_key["id"]),
                public_key=str(add_key["public_key"]),
                created_at=str(add_key.get("created_at") or now()),
            )
        )
        changed = True

    if revoke_key:
        found = False
        for k in env.keys:
            if k.id == revoke_key:
                k.enabled, found = False, True
        if not found:
            raise SystemExit(f"找不到 key: {revoke_key}")
        changed = True

    if changed:
        env.save(cfg)
        verifier = fix_token_verifier(cfg, env.name)
        ensure_token_perms(cfg, env.name)
        _write_unit(cfg, env, verifier, install=env.enabled)
        if env.enabled:
            systemctl_user(cfg, "daemon-reload")
            systemctl_user(cfg, "restart", env.name)

    return {
        "changed": changed,
        "handled": handled,
        "mcp_client": mcp_client,
        "env": _env_summary(env),
    }


# ---------------------------------------------------------------- new


def cmd_new(cfg: Config, args) -> int:
    user = invoking_user()
    priv, pub = keys.new_keypair()
    ts = now()
    kid = keys.key_id(pub, args.name)
    priv_path = Path(user.pw_dir) / ".config/gemini-task-agent/keys" / f"{kid}.pem"

    if args.dry_run:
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
            created_at=ts,
            keys=[Key(id=kid, public_key=pub, created_at=ts)],
        )
        print(render_unit(env, "DRY-RUN-TOKEN"))
        print(keys.pretty_key_report(env.name, kid, priv_path, pub))
        return 0

    payload = {
        "name": args.name,
        "image": args.image or "",
        "project_dir": args.project or "",
        "cpus": args.cpus or "",
        "memory": args.memory or "",
        "pids": args.pids,
        "render_node": args.render_node or "",
        "key_id": kid,
        "public_key": pub,
        "created_at": ts,
        "no_start": bool(args.no_start),
    }
    if _running_as_agent(cfg) or (os.geteuid() == 0 and not ctl.socket_available(cfg)):
        res = create_env_local(cfg, **payload)
    else:
        res = ctl.call(cfg, "env_new", payload)

    info = res["env"]
    if res["existed"]:
        keys_str = ", ".join(info.get("active_key_ids") or []) or "无"
        print(f"环境已存在: {info['name']}（端口 {info['port']}，key: {keys_str}）")
        if res.get("restarted"):
            print(f"已确保服务启动；需要新私钥请用: gta edit {info['name']} --regenerate-key")
        return 0

    _write_caller_private_key(priv_path, priv, user)
    print(keys.pretty_key_report(info["name"], kid, priv_path, pub))
    return 0


# ---------------------------------------------------------------- list


def cmd_list(cfg: Config, args) -> int:
    envs = list_envs(cfg)
    query_names = [e.container for e in envs] if args.json else [e.container for e in envs if e.enabled]
    states_map: dict[str, str] = {}
    if query_names:
        resp = ctl.try_call(cfg, "env_states", {"containers": query_names})
        if resp and isinstance(resp.get("states"), dict):
            states_map = resp["states"]
        else:
            states_map = containers_state(cfg, query_names)

    if args.json:
        print(
            json.dumps(
                [{**e.__dict__, "state": states_map.get(e.container, "unknown")} for e in envs],
                ensure_ascii=False,
                default=str,
            )
        )
        return 0
    if not envs:
        print("（没有环境）")
        return 0
    print(f"{'NAME':<20} {'STATE':<10} {'PORT':<7} {'GPU':<8} {'KEYS':<5} IMAGE")
    for e in envs:
        state = states_map.get(e.container, "unknown") if e.enabled else "disabled"
        print(
            f"{e.name:<20} {state:<10} {e.port:<7} "
            f"{'yes' if e.devices else 'no':<8} {len(e.active_keys):<5} {e.image}"
        )
    return 0


# ---------------------------------------------------------------- edit


def cmd_edit(cfg: Config, args) -> int:
    user = invoking_user()
    priv = None
    pub = ""
    kid = ""
    priv_path = None
    add_key = None

    if args.regenerate_key:
        priv, pub = keys.new_keypair()
        ts = now()
        kid = keys.key_id(pub, args.name)
        priv_path = Path(user.pw_dir) / ".config/gemini-task-agent/keys" / f"{kid}.pem"
        add_key = {"id": kid, "public_key": pub, "created_at": ts, "revoke_others": True}

    revoke_mcp = getattr(args, "revoke_mcp_client", "") or ""
    payload = {
        "name": args.name,
        "image": args.image,
        "cpus": args.cpus,
        "memory": args.memory,
        "pids": args.pids,
        "render_node": args.render_node,
        "devices": list(args.device) if args.device else None,
        "enable": args.enable,
        "add_key": add_key,
        "revoke_key": args.revoke_key,
        "create_mcp_client": bool(getattr(args, "mcp_client", False)),
        "revoke_mcp_client": revoke_mcp,
    }
    if _running_as_agent(cfg) or (os.geteuid() == 0 and not ctl.socket_available(cfg)):
        res = edit_env_local(cfg, **payload)
    else:
        res = ctl.call(cfg, "env_edit", payload)

    if args.regenerate_key and priv is not None and priv_path is not None:
        _write_caller_private_key(priv_path, priv, user)
        print(keys.pretty_key_report(args.name, kid, priv_path, pub))

    if res.get("mcp_client"):
        print(json.dumps(res["mcp_client"], ensure_ascii=False, indent=2))

    if revoke_mcp:
        print(f"已吊销 MCP client {revoke_mcp}（其 token 立即失效）")

    if not res.get("changed"):
        if not res.get("handled"):
            print("没有改动。")
        return 0

    print(f"已更新环境 {args.name}")
    return 0
