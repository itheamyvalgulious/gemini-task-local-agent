"""系统命令封装：以 agentdev 身份执行 podman / systemctl --user。

CLI 自身可能以 root 运行（setup/new/edit），但容器必须属于 agent_user，
否则 rootless 存储、linger、Quadlet 都不对。
"""

from __future__ import annotations

import os
import pwd
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from .context import Config, agent_pw, xdg_runtime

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
    env_map = {
        "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR") or rt if os.geteuid() == pw.pw_uid else rt,
        "DBUS_SESSION_BUS_ADDRESS": (
            os.environ.get("DBUS_SESSION_BUS_ADDRESS") or f"unix:path={rt}/bus"
            if os.geteuid() == pw.pw_uid
            else f"unix:path={rt}/bus"
        ),
        "HOME": os.environ.get("HOME") or pw.pw_dir if os.geteuid() == pw.pw_uid else pw.pw_dir,
        **(extra_env or {}),
    }
    if os.geteuid() == pw.pw_uid:
        return run(cmd, check=check, env=env_map, stream=stream, inherit=inherit)
    assignments = [f"{k}={v}" for k, v in env_map.items()]
    sudo = ["sudo", "-n"] if noninteractive else ["sudo"]
    return run([*sudo, "-u", cfg.agent_user, *assignments, *cmd], check=check, stream=stream, inherit=inherit)


def ensure_agent_dir(cfg: Config, path: Path, boundary: Path | None = None) -> None:
    """创建目录；若以 root 运行，同时把新建父目录（不超过边界）归还 agent_user。"""
    pw = agent_pw(cfg)
    if pw is None or os.geteuid() != 0:
        path.mkdir(parents=True, exist_ok=True)
        return

    agent_home = Path(pw.pw_dir)
    if boundary is None:
        if path.is_relative_to(agent_home):
            boundary = agent_home
        elif path.is_relative_to(cfg.state_dir):
            boundary = cfg.state_dir

    never_chown = {Path("/"), Path("/home"), Path("/var/lib")}
    to_chown: list[Path] = []
    cur = path
    while cur not in never_chown:
        if not cur.exists():
            to_chown.append(cur)
        if boundary is not None and (cur == boundary or not cur.is_relative_to(boundary)):
            break
        if cur.parent == cur:
            break
        cur = cur.parent
    if path not in to_chown and path not in never_chown:
        if boundary is None or path.is_relative_to(boundary):
            to_chown.append(path)

    path.mkdir(parents=True, exist_ok=True)
    for d in reversed(to_chown):
        if d.exists() and d not in never_chown:
            shutil.chown(d, user=pw.pw_name, group=pw.pw_gid)


def ensure_user_manager(cfg: Config) -> None:
    """确保 agent_user 的 user@.service 已启动（否则 systemctl --user 连不上 bus）。"""
    pw = pwd.getpwnam(cfg.agent_user)
    uid = pw.pw_uid
    if uid in _MANAGER_READY:
        return
    private = Path(f"/run/user/{uid}/systemd/private")
    if private.exists():
        _MANAGER_READY.add(uid)
        return
    unit = f"user@{uid}.service"
    if os.geteuid() != 0:
        raise RuntimeError(
            f"{cfg.agent_user} 的 user manager ({unit}) 未运行（缺少 {private}）。\n"
            "请先运行一次：sudo gta setup"
        )
    run(["systemctl", "start", unit])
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


def containers_state(cfg: Config, names: list[str]) -> dict[str, str]:
    """批量查询容器状态，一次 podman inspect 覆盖多个环境。"""
    if not names:
        return {}
    res = as_agent(
        cfg,
        ["podman", "inspect", "--format", "{{.Name}}\t{{.State.Status}}", *names],
        noninteractive=True,
    )
    states: dict[str, str] = {}
    for line in res.out.splitlines():
        if "\t" not in line:
            continue
        cname, status = line.split("\t", 1)
        cname = cname.strip().lstrip("/")
        if cname:
            states[cname] = status.strip() or "unknown"
    err = (res.err or "").lower()
    no_sudo = not res.ok and ("password" in err or "sudo" in err or "terminal" in err)
    for name in names:
        if name not in states:
            states[name] = "unknown" if no_sudo else "absent"
    return states


def container_state(cfg: Config, name: str) -> str:
    return containers_state(cfg, [name]).get(name, "unknown")


def systemctl_system(*args: str, check: bool = False) -> Result:
    return run(["systemctl", *args], check=check)
