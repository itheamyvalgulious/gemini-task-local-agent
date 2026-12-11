"""系统命令封装：以 agentdev 身份执行 podman / systemctl --user。

CLI 自身可能以 root 运行（setup/new/edit），但容器必须属于 agent_user，
否则 rootless 存储、linger、Quadlet 都不对。
"""

from __future__ import annotations

import os
import pwd
import shlex
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from .context import Config, xdg_runtime

_MANAGER_READY: set[int] = set()


@dataclass
class Result:
    code: int
    out: str
    err: str

    @property
    def ok(self) -> bool:
        return self.code == 0


def run(
    cmd: list[str],
    *,
    check: bool = False,
    env: dict | None = None,
    input: str | None = None,
    stream: bool = False,
) -> Result:
    full_env = {**os.environ, **(env or {})}
    if stream:
        import sys

        lines: list[str] = []
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, env=full_env, stdin=subprocess.PIPE if input else None,
        )
        if input:
            proc.stdin.write(input)
            proc.stdin.close()
        for line in proc.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            lines.append(line)
        proc.wait()
        out = "".join(lines)
        res = Result(proc.returncode, out, "")
    else:
        proc = subprocess.run(cmd, capture_output=True, text=True, env=full_env, input=input)
        res = Result(proc.returncode, proc.stdout, proc.stderr)
    if check and not res.ok:
        raise RuntimeError(f"命令失败 ({res.code}): {' '.join(shlex.quote(c) for c in cmd)}\n{res.err.strip()}")
    return res


def as_agent(cfg: Config, cmd: list[str], *, check: bool = False, noninteractive: bool = False) -> Result:
    """以 agent_user 身份执行，并带上它的 XDG_RUNTIME_DIR 与 session bus。"""
    pw = pwd.getpwnam(cfg.agent_user)
    env = {
        "XDG_RUNTIME_DIR": xdg_runtime(pw.pw_uid),
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path={xdg_runtime(pw.pw_uid)}/bus",
        "HOME": pw.pw_dir,
    }
    sudo = ["sudo", "-n"] if noninteractive else ["sudo"]
    return run([*sudo, "-u", cfg.agent_user, *cmd], check=check, env=env)


def ensure_user_manager(cfg: Config) -> None:
    """确保 agent_user 的 user@.service 已启动（否则 systemctl --user 连不上 bus）。"""
    pw = pwd.getpwnam(cfg.agent_user)
    uid = pw.pw_uid
    if uid in _MANAGER_READY:
        return
    run(["systemctl", "start", f"user@{uid}.service"])
    bus = Path(f"/run/user/{uid}/bus")
    for _ in range(50):
        if bus.exists():
            break
        time.sleep(0.1)
    _MANAGER_READY.add(uid)


def systemctl_user(cfg: Config, *args: str, check: bool = False) -> Result:
    ensure_user_manager(cfg)
    return as_agent(cfg, ["systemctl", "--user", *args], check=check)


def podman(cfg: Config, *args: str, check: bool = False) -> Result:
    return as_agent(cfg, ["podman", *args], check=check)


def container_state(cfg: Config, name: str) -> str:
    res = as_agent(cfg, ["podman", "inspect", "--format", "{{.State.Status}}", name], noninteractive=True)
    if not res.ok:
        return "absent"
    return res.out.strip() or "unknown"


def systemctl_system(*args: str, check: bool = False) -> Result:
    return run(["systemctl", *args], check=check)
