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
    inherit: bool = False,
) -> Result:
    full_env = {**os.environ, **(env or {})}
    if inherit:
        # 完全继承终端：给需要 TTY 检测 / 交互输入的 CLI（如 tailscale up 打印授权链接）
        proc = subprocess.run(cmd, env=full_env, input=None)
        res = Result(proc.returncode, "", "")
    elif stream:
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


def as_agent(
    cfg: Config,
    cmd: list[str],
    *,
    check: bool = False,
    noninteractive: bool = False,
    extra_env: dict[str, str] | None = None,
    stream: bool = False,
    inherit: bool = False,
) -> Result:
    """以 agent_user 身份执行，并把运行环境作为参数传给它。

    注意：sudo 默认会清掉环境变量，所以 XDG_RUNTIME_DIR / DBUS_SESSION_BUS_ADDRESS
    必须写成 `sudo -u user VAR=value cmd` 形式，不能只放在父进程的 env 里，
    否则 systemctl --user 会报 "Failed to connect to bus: 找不到介质"。
    """
    pw = pwd.getpwnam(cfg.agent_user)
    rt = xdg_runtime(pw.pw_uid)
    assignments = [
        f"XDG_RUNTIME_DIR={rt}",
        f"DBUS_SESSION_BUS_ADDRESS=unix:path={rt}/bus",
        f"HOME={pw.pw_dir}",
    ]
    assignments += [f"{k}={v}" for k, v in (extra_env or {}).items()]
    sudo = ["sudo", "-n"] if noninteractive else ["sudo"]
    return run([*sudo, "-u", cfg.agent_user, *assignments, *cmd], check=check, stream=stream, inherit=inherit)


def ensure_user_manager(cfg: Config) -> None:
    """确保 agent_user 的 user@.service 已启动（否则 systemctl --user 连不上 bus）。"""
    pw = pwd.getpwnam(cfg.agent_user)
    uid = pw.pw_uid
    if uid in _MANAGER_READY:
        return
    unit = f"user@{uid}.service"
    run(["systemctl", "start", unit])
    private = Path(f"/run/user/{uid}/systemd/private")
    for _ in range(50):
        if private.exists():
            break
        time.sleep(0.1)
    if not private.exists():
        raise RuntimeError(
            f"{unit} 已启动但 {private} 未出现。请检查:\n"
            f"  sudo systemctl status {unit} --no-pager\n"
            f"  sudo loginctl show-user {cfg.agent_user} -p Linger"
        )
    _MANAGER_READY.add(uid)


def systemctl_user(cfg: Config, *args: str, check: bool = False) -> Result:
    ensure_user_manager(cfg)
    return as_agent(cfg, ["systemctl", "--user", *args], check=check)


def podman(cfg: Config, *args: str, check: bool = False) -> Result:
    return as_agent(cfg, ["podman", *args], check=check)


def container_state(cfg: Config, name: str) -> str:
    res = as_agent(cfg, ["podman", "inspect", "--format", "{{.State.Status}}", name], noninteractive=True)
    if not res.ok:
        err = (res.err or "").lower()
        if "password" in err or "sudo" in err or "terminal" in err:
            return "unknown"  # 无免密 sudo，无法查询
        return "absent"
    return res.out.strip() or "unknown"


def systemctl_system(*args: str, check: bool = False) -> Result:
    return run(["systemctl", *args], check=check)
