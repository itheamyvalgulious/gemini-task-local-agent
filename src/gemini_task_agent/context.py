"""全局配置与路径解析。

配置来源优先级：环境变量 GTA_CONFIG > /etc/gemini-task-agent/config.toml > 内置默认值。
所有系统级状态放在 state_dir（默认 /var/lib/gemini-task-agent），其中不含私钥。
"""

from __future__ import annotations

import os
import pwd
import shutil
import tempfile
import tomllib
from dataclasses import dataclass, field, fields, replace
from pathlib import Path

RUNTIME_KEYS = frozenset({"service_mode"})
VALID_SERVICE_MODES = frozenset({"bridge", "mcp", "both"})

def config_path() -> Path:
    return Path(os.environ.get("GTA_CONFIG", "/etc/gemini-task-agent/config.toml"))


def state_dir() -> Path:
    return Path(os.environ.get("GTA_STATE_DIR", "/var/lib/gemini-task-agent"))


def venv_dir() -> Path:
    return Path(os.environ.get("GTA_VENV", "/opt/gemini-task-agent/venv"))


@dataclass(frozen=True)
class Config:
    # 运行容器的专用账户（不允许有 sudo / docker 组）
    agent_user: str = "agentdev"
    # 默认镜像
    image: str = "localhost/agent-dev:latest"
    # bridge 监听地址与端口（只绑回环）
    bridge_host: str = "127.0.0.1"
    bridge_port: int = 8081
    # 环境端口分配区间（每个环境一个）
    env_port_range: tuple[int, int] = (44801, 44999)
    # bridge 数据目录
    state_dir: Path = field(default_factory=state_dir)
    # 默认资源限制
    cpus: str = "6"
    memory: str = "12g"
    pids: int = 4096
    # 默认设备与 render node
    devices: tuple[str, ...] = ("nvidia.com/gpu=all",)
    render_node: str = "/dev/dri/renderD129"
    # 镜像构建：代理与 apt 镜像源（留空表示直连官方源）
    build_proxy: str = ""
    apt_mirror: str = ""
    # 隧道
    tunnel_name: str = "gta"
    tunnel_hostname: str = ""
    tunnel_id: str = ""
    tunnel_mode: str = ""   # "" | "named" | "quick" | "tailscale"
    tunnel_proxy: str = ""  # tailscaled 出站代理；空=不配置（由 --proxy 或环境变量决定）
    # 服务模式：bridge = REST 反代（默认）；mcp = MCP JSON-RPC 服务（同端口二选一）
    service_mode: str = "bridge"
    # 允许通过本地控制套接字操作环境的宿主用户（除 root 与 agent_user 外）
    ctl_users: tuple[str, ...] = ()

    @property
    def envs_dir(self) -> Path:
        return self.state_dir / "envs"

    @property
    def bridge_dir(self) -> Path:
        return self.state_dir / "bridge"

    @property
    def ctl_dir(self) -> Path:
        return self.state_dir / "ctl"

    @property
    def ctl_socket(self) -> Path:
        return self.ctl_dir / "gta.sock"

    @property
    def runtime_config_path(self) -> Path:
        return self.state_dir / "runtime.toml"


def _coerce(dc, key: str, value):
    f = next(f for f in fields(dc) if f.name == key)
    if f.type is Path or key == "state_dir":
        return Path(str(value))
    return value


def load() -> Config:
    data: dict = {}
    path = config_path()
    if path.is_file():
        try:
            data = tomllib.loads(path.read_text())
        except (OSError, tomllib.TOMLDecodeError) as exc:  # pragma: no cover
            raise SystemExit(f"配置文件解析失败: {path}: {exc}") from exc

    base = Config()
    known = {f.name for f in fields(Config)}
    kwargs = {}
    for k, v in data.items():
        if k not in known:
            continue
        if k in ("devices", "ctl_users"):
            v = tuple(v)
        if k == "env_port_range":
            v = (int(v[0]), int(v[1]))
        if k == "state_dir":
            v = Path(v)
        kwargs[k] = v
    cfg = Config(**{**{f.name: getattr(base, f.name) for f in fields(Config)}, **kwargs})
    return _apply_runtime_overrides(cfg)


def _apply_runtime_overrides(cfg: Config) -> Config:
    """只从 runtime.toml 叠加允许运行时修改的字段，防止提权覆盖核心配置。"""
    rt_path = cfg.runtime_config_path
    if not rt_path.is_file():
        return cfg
    try:
        rt_data = tomllib.loads(rt_path.read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return cfg
    updates: dict = {}
    for k, v in rt_data.items():
        if k not in RUNTIME_KEYS:
            continue
        if k == "service_mode" and isinstance(v, str) and v in VALID_SERVICE_MODES:
            updates[k] = v
    return replace(cfg, **updates) if updates else cfg


def save_runtime(cfg: Config, **values: str) -> None:
    """原子更新 state_dir/runtime.toml 中的白名单运行时配置。"""
    for k, v in values.items():
        if k not in RUNTIME_KEYS:
            raise ValueError(f"不允许写入 runtime.toml 的配置项: {k}")
        if k == "service_mode" and v not in VALID_SERVICE_MODES:
            raise ValueError(f"无效的 service_mode: {v}")

    rt_path = cfg.runtime_config_path
    existing: dict[str, str] = {}
    if rt_path.is_file():
        try:
            raw = tomllib.loads(rt_path.read_text())
            for k, v in raw.items():
                if k in RUNTIME_KEYS and isinstance(v, str):
                    existing[k] = v
        except (OSError, tomllib.TOMLDecodeError):
            existing = {}

    existing.update(values)
    content = "".join(f'{k} = "{existing[k]}"\n' for k in sorted(existing))

    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".runtime-", suffix=".toml", dir=cfg.state_dir)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        tmp_path.chmod(0o644)
        if os.geteuid() == 0 and (pw := agent_pw(cfg)) is not None:
            shutil.chown(tmp_path, user=pw.pw_name, group=pw.pw_gid)
        os.replace(tmp_path, rt_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def invoking_user() -> pwd.struct_passwd:
    """CLI 可能在 sudo 下运行；返回真实调用者而不是 root。"""
    sudo_user = os.environ.get("SUDO_USER")
    name = sudo_user or pwd.getpwuid(os.getuid()).pw_name
    return pwd.getpwnam(name)


def agent_pw(cfg: Config) -> pwd.struct_passwd | None:
    try:
        return pwd.getpwnam(cfg.agent_user)
    except KeyError:
        return None


def require_root(action: str) -> None:
    if os.geteuid() != 0:
        raise SystemExit(f"{action} 需要 root 权限，请用 sudo 运行。")


def xdg_runtime(uid: int) -> str:
    return f"/run/user/{uid}"
