"""本地控制守护进程：在 agent_user 的 user session 中通过 Unix Socket 执行特权隔离操作。

支持 systemd socket 激活（LISTEN_PID / LISTEN_FDS=1），空闲超时后自动退出，
并按内核 SO_PEERCRED 校验调用方 UID。
"""

from __future__ import annotations

import argparse
import json
import os
import pwd
import socket
import struct
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import __version__, context, env_cmd, service, system
from .ctl import MAX_LINE_BYTES
from .state import Environment

_SO_PEERCRED = getattr(socket, "SO_PEERCRED", 17)
_UCRED_FMT = "iII"
_UCRED_SIZE = struct.calcsize(_UCRED_FMT)


def peer_uid(conn: socket.socket) -> int:
    """从内核 SO_PEERCRED 读取对端进程的有效 UID（不可伪造）。"""
    cred = conn.getsockopt(socket.SOL_SOCKET, _SO_PEERCRED, _UCRED_SIZE)
    _pid, uid, _gid = struct.unpack(_UCRED_FMT, cred)
    return uid


def allowed_uids(cfg: context.Config) -> set[int]:
    """返回允许调用控制套接字的宿主机 UID 集合。"""
    uids = {0, os.getuid()}
    if (pw := context.agent_pw(cfg)) is not None:
        uids.add(pw.pw_uid)
    for item in cfg.ctl_users:
        if not item:
            continue
        if item.isdigit():
            uids.add(int(item))
            continue
        try:
            uids.add(pwd.getpwnam(item).pw_uid)
        except KeyError:
            continue
    return uids


def _is_socket_activated() -> bool:
    if os.environ.get("LISTEN_PID") != str(os.getpid()):
        return False
    try:
        return int(os.environ.get("LISTEN_FDS", "0")) >= 1
    except ValueError:
        return False


def _acquire_socket(socket_path: Path | None) -> tuple[socket.socket, bool]:
    if _is_socket_activated():
        return socket.socket(socket.AF_UNIX, socket.SOCK_STREAM, fileno=3), True
    if socket_path is None:
        raise ValueError("非 systemd socket 激活模式下必须提供 socket_path")
    socket_path.parent.mkdir(parents=True, exist_ok=True)
    socket_path.unlink(missing_ok=True)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        srv.bind(str(socket_path))
        socket_path.chmod(0o660)
        srv.listen(16)
    except Exception:
        srv.close()
        raise
    return srv, False


def _recv_request_line(conn: socket.socket) -> bytes:
    buf = bytearray()
    while True:
        chunk = conn.recv(65536)
        if not chunk:
            break
        nl = chunk.find(b"\n")
        if nl != -1:
            buf.extend(chunk[:nl])
            break
        buf.extend(chunk)
        if len(buf) > MAX_LINE_BYTES:
            raise ValueError("请求超过最大长度限制")
    return bytes(buf)


def _send_json(conn: socket.socket, payload: dict[str, Any]) -> None:
    data = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8") + b"\n"
    conn.sendall(data)


def _dispatch(cfg: context.Config, op: str, args: dict[str, Any]) -> dict[str, Any]:
    if op == "ping":
        return {"uid": os.getuid(), "version": __version__}
    if op == "env_new":
        if "name" not in args:
            raise ValueError("缺少参数 name")
        return env_cmd.create_env_local(
            cfg,
            name=str(args["name"]),
            image=str(args.get("image") or ""),
            project_dir=str(args.get("project_dir") or ""),
            cpus=str(args.get("cpus") or ""),
            memory=str(args.get("memory") or ""),
            pids=args.get("pids"),
            render_node=str(args.get("render_node") or ""),
            key_id=str(args.get("key_id") or ""),
            public_key=str(args.get("public_key") or ""),
            created_at=str(args.get("created_at") or ""),
            no_start=bool(args.get("no_start", False)),
        )
    if op == "env_edit":
        if "name" not in args:
            raise ValueError("缺少参数 name")
        return env_cmd.edit_env_local(
            cfg,
            name=str(args["name"]),
            image=args.get("image"),
            cpus=args.get("cpus"),
            memory=args.get("memory"),
            pids=args.get("pids"),
            render_node=args.get("render_node"),
            devices=args.get("devices"),
            enable=args.get("enable"),
            add_key=args.get("add_key"),
            revoke_key=args.get("revoke_key"),
            create_mcp_client=bool(args.get("create_mcp_client", False)),
            revoke_mcp_client=str(args.get("revoke_mcp_client") or ""),
        )
    if op == "env_states":
        names = [str(x) for x in args.get("containers", [])]
        return {"states": system.containers_state(cfg, names)}
    if op == "bridge_start":
        return service.bridge_start_local(
            cfg,
            envs=bool(args.get("envs", True)),
            mode=str(args.get("mode") or ""),
        )
    if op == "bridge_stop":
        return service.bridge_stop_local(cfg, envs=bool(args.get("envs", False)))
    if op == "bridge_status":
        return service.bridge_status_local(cfg)
    if op == "service_restart":
        unit = str(args.get("unit") or "")
        if unit != "gemini-task-bridge" and not Environment.path(cfg, unit).is_file():
            raise ValueError(f"不允许重启未知单元: {unit}")
        system.systemctl_user(cfg, "restart", unit, check=True)
        return {"restarted": True, "unit": unit}
    raise ValueError(f"未知操作: {op}")


def _handle_conn(conn: socket.socket, cfg: context.Config) -> None:
    try:
        uid = peer_uid(conn)
    except OSError:
        _send_json(conn, {"ok": False, "error": "无法验证调用方身份", "code": "forbidden"})
        return

    if uid not in allowed_uids(cfg):
        _send_json(conn, {"ok": False, "error": f"拒绝未授权用户 (uid={uid})", "code": "forbidden"})
        return

    try:
        conn.settimeout(10.0)
        raw = _recv_request_line(conn)
        if not raw:
            _send_json(conn, {"ok": False, "error": "空请求", "code": "bad_request"})
            return
        req = json.loads(raw.decode("utf-8"))
        if not isinstance(req, dict) or not isinstance(req.get("op"), str):
            _send_json(conn, {"ok": False, "error": "无效请求格式", "code": "bad_request"})
            return
        args = req.get("args")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            _send_json(conn, {"ok": False, "error": "args 必须是对象", "code": "bad_request"})
            return
        data = _dispatch(cfg, req["op"], args)
        _send_json(conn, {"ok": True, "data": data})
    except SystemExit as exc:
        msg = str(exc.code) if exc.code and not isinstance(exc.code, int) else "操作失败"
        _send_json(conn, {"ok": False, "error": msg, "code": "error"})
    except (RuntimeError, PermissionError, KeyError, ValueError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        _send_json(conn, {"ok": False, "error": str(exc), "code": "error"})
    except Exception as exc:
        _send_json(conn, {"ok": False, "error": str(exc), "code": "error"})


def serve(
    cfg_loader: Callable[[], context.Config] = context.load,
    *,
    socket_path: Path | None = None,
    idle_timeout: float = 60.0,
    stop_event: threading.Event | None = None,
) -> None:
    """运行单线程按需控制循环；支持空闲超时自动退出。"""
    initial_cfg = cfg_loader()
    effective_path = socket_path if socket_path is not None else initial_cfg.ctl_socket
    srv, socket_activated = _acquire_socket(effective_path)
    last_activity = time.monotonic()

    try:
        if stop_event is not None:
            poll = min(idle_timeout, 0.2) if idle_timeout > 0 else 0.2
            srv.settimeout(poll)
        elif idle_timeout > 0:
            srv.settimeout(idle_timeout)
        else:
            srv.settimeout(None)

        while True:
            if stop_event is not None and stop_event.is_set():
                break
            try:
                conn, _ = srv.accept()
            except TimeoutError:
                if stop_event is not None and stop_event.is_set():
                    break
                if idle_timeout > 0 and (time.monotonic() - last_activity) >= idle_timeout:
                    break
                continue
            with conn:
                _handle_conn(conn, cfg_loader())
            last_activity = time.monotonic()
    finally:
        srv.close()
        if not socket_activated and effective_path is not None:
            effective_path.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="gemini-task-agent 本地控制守护进程")
    p.add_argument("--socket", type=Path, default=None, help="自定义监听套接字路径（非 socket 激活模式）")
    p.add_argument("--idle-timeout", type=float, default=60.0, help="空闲退出秒数（0 表示永不超时）")
    args = p.parse_args(argv)
    serve(socket_path=args.socket, idle_timeout=args.idle_timeout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
