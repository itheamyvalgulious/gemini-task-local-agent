"""环境（environment）元数据：一个环境 = 一个长效容器 + 一组公钥。

env.toml 只存公开信息（公钥、端口、资源限制、容器名），不含私钥，
因此可以放心让非 root 用户读取（`gta list`）。
"""

from __future__ import annotations

import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .context import Config


@dataclass
class Key:
    id: str
    public_key: str
    enabled: bool = True
    created_at: str = ""


@dataclass
class Environment:
    name: str
    enabled: bool = True
    image: str = ""
    container: str = ""
    port: int = 0
    project_dir: str = ""
    cpus: str = "8"
    memory: str = "24g"
    pids: int = 4096
    devices: list[str] = field(default_factory=lambda: ["nvidia.com/gpu=all"])
    render_node: str = "/dev/dri/renderD129"
    created_at: str = ""
    keys: list[Key] = field(default_factory=list)

    # ---------- 持久化 ----------

    @staticmethod
    def path(cfg: Config, name: str) -> Path:
        return cfg.envs_dir / name / "env.toml"

    @classmethod
    def load(cls, cfg: Config, name: str) -> "Environment":
        p = cls.path(cfg, name)
        if not p.is_file():
            raise KeyError(name)
        data = tomllib.loads(p.read_text())
        keys = [
            Key(
                id=k["id"],
                public_key=k["public_key"],
                enabled=bool(k.get("enabled", True)),
                created_at=k.get("created_at", ""),
            )
            for k in data.pop("keys", [])
        ]
        env = cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})
        env.keys = keys
        return env

    def save(self, cfg: Config) -> None:
        d = cfg.envs_dir / self.name
        d.mkdir(parents=True, exist_ok=True)
        lines = [
            f'name = "{self.name}"',
            f"enabled = {str(self.enabled).lower()}",
            f'image = "{self.image}"',
            f'container = "{self.container}"',
            f"port = {self.port}",
            f'project_dir = "{self.project_dir}"',
            f'cpus = "{self.cpus}"',
            f'memory = "{self.memory}"',
            f"pids = {self.pids}",
            f"devices = [{', '.join(f'\"{x}\"' for x in self.devices)}]",
            f'render_node = "{self.render_node}"',
            f'created_at = "{self.created_at}"',
        ]
        for k in self.keys:
            lines += [
                "",
                "[[keys]]",
                f'id = "{k.id}"',
                f'public_key = "{k.public_key}"',
                f"enabled = {str(k.enabled).lower()}",
                f'created_at = "{k.created_at}"',
            ]
        p = d / "env.toml"
        p.write_text("\n".join(lines) + "\n")
        p.chmod(0o644)

    # ---------- 派生属性 ----------

    @property
    def active_keys(self) -> list[Key]:
        return [k for k in self.keys if k.enabled]

    @property
    def container_name(self) -> str:
        return self.container


def list_envs(cfg: Config) -> list[Environment]:
    if not cfg.envs_dir.is_dir():
        return []
    out = []
    for d in sorted(cfg.envs_dir.iterdir()):
        if (d / "env.toml").is_file():
            try:
                out.append(Environment.load(cfg, d.name))
            except Exception:
                continue
    return out


def allocate_port(cfg: Config) -> int:
    lo, hi = cfg.env_port_range
    used = {e.port for e in list_envs(cfg)}
    for port in range(lo, hi + 1):
        if port not in used:
            return port
    raise SystemExit(f"端口区间 {lo}-{hi} 已用尽")


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
