"""本地控制客户端：通过 Unix Domain Socket 调用 agent_user 的 gta-ctl 服务。

全部使用标准库（socket/json），不依赖 [bridge] 额外依赖。
"""

from __future__ import annotations

import json
import os
import pwd
import socket
from typing import Any

from .context import Config

MAX_LINE_BYTES = 1024 * 1024
DEFAULT_TIMEOUT = 60.0


class CtlError(RuntimeError):
    """本地控制通道调用失败。"""

    def __init__(self, message: str, *, code: str = "error") -> None:
        super().__init__(message)
        self.code = code


def _caller_username() -> str:
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return str(os.getuid())


def socket_available(cfg: Config) -> bool:
    """检查控制套接字是否存在且可识别为 socket。"""
    try:
        return cfg.ctl_socket.is_socket()
    except OSError:
        return False


def _recv_line(sock: socket.socket) -> bytes:
    buf = bytearray()
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            break
        nl = chunk.find(b"\n")
        if nl != -1:
            buf.extend(chunk[:nl])
            break
        buf.extend(chunk)
        if len(buf) > MAX_LINE_BYTES:
            raise CtlError("控制服务响应超过长度限制", code="io_error")
    return bytes(buf)


def call(
    cfg: Config,
    op: str,
    args: dict[str, Any] | None = None,
    *,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """向控制服务发送单次 JSON-line 请求并返回 data 字段。"""
    sock_path = cfg.ctl_socket
    payload = json.dumps({"op": op, "args": args or {}}, ensure_ascii=False).encode("utf-8") + b"\n"
    if len(payload) > MAX_LINE_BYTES:
        raise CtlError("控制请求超过长度限制", code="error")

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        try:
            sock.connect(str(sock_path))
        except PermissionError as exc:
            raise CtlError(
                f"当前用户无权访问控制套接字 ({sock_path})。请运行: sudo gta setup --ctl-user {_caller_username()}",
                code="forbidden",
            ) from exc
        except (FileNotFoundError, ConnectionRefusedError) as exc:
            raise CtlError(
                f"控制服务未运行 ({sock_path})。请先运行一次：sudo gta setup",
                code="unavailable",
            ) from exc
        except OSError as exc:
            raise CtlError(f"连接控制服务失败 ({sock_path}): {exc}", code="io_error") from exc

        try:
            sock.sendall(payload)
            sock.shutdown(socket.SHUT_WR)
            raw = _recv_line(sock)
        except OSError as exc:
            raise CtlError(f"控制通道通信失败: {exc}", code="io_error") from exc
    finally:
        sock.close()

    if not raw:
        raise CtlError("控制服务未返回有效响应", code="io_error")
    try:
        resp = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CtlError(f"控制服务响应解析失败: {exc}", code="io_error") from exc

    if not isinstance(resp, dict):
        raise CtlError("控制服务响应格式无效", code="io_error")
    if not resp.get("ok"):
        raise CtlError(
            str(resp.get("error") or "控制服务返回错误"),
            code=str(resp.get("code") or "error"),
        )
    data = resp.get("data")
    return data if isinstance(data, dict) else {}


def try_call(
    cfg: Config,
    op: str,
    args: dict[str, Any] | None = None,
    *,
    timeout: float = 5.0,
) -> dict[str, Any] | None:
    """只读场景调用控制服务；套接字不可用或不可达时返回 None。"""
    try:
        return call(cfg, op, args, timeout=timeout)
    except (CtlError, OSError):
        return None
