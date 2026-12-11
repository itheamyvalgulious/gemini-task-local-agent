"""MCP 服务端（Streamable HTTP，无状态 JSON-RPC）。

与 REST bridge 二选一运行（同一个 8081 端口、同一套 Ed25519 签名）：
`gta run --mode mcp` 时本模块代替 bridge/app.py。

鉴权：每个 JSON-RPC POST 都要带 X-Client-Id / X-Timestamp / X-Nonce / X-Sig，
签名原文 canonical = POST "\\n" "/mcp" "\\n" ts "\\n" nonce "\\n" hex(sha256(body))。
验签通过后，根据 key_id 绑定的环境限定该会话只能操作那个环境。

工具：
  exec_sync / exec_async / job_status / job_list / job_kill
  file_download_sync / file_upload_sync / file_download_async / file_upload_async
  file_result / image_view
"""

from __future__ import annotations

import asyncio
import base64
import json
import secrets
import sqlite3
import time
import uuid
from pathlib import Path

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from .. import keys
from ..context import Config, load
from ..state import Environment, list_envs
from .app import _audit, _cfg, _db, _deny, _envs

MAX_TRANSFER = 32 * 1024 * 1024  # 同步传输上限（base64 解码后）
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")

app = FastAPI(title="gemini-task-mcp", docs_url=None, redoc_url=None)
_client = httpx.AsyncClient(timeout=httpx.Timeout(connect=5, read=None, write=60, pool=5))


# --------------------------------------------------------------- jobs 存储


def _jobs_db(cfg: Config) -> sqlite3.Connection:
    cfg.bridge_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(cfg.bridge_dir / "jobs.db")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY, env TEXT, kind TEXT, state TEXT,
            execd_id TEXT, path TEXT, size INTEGER, error TEXT,
            created REAL, updated REAL
        )"""
    )
    return conn


def _job_new(cfg: Config, env: Environment, kind: str, path: str = "", execd_id: str = "") -> str:
    job_id = "job_" + uuid.uuid4().hex[:16]
    now = time.time()
    conn = _jobs_db(cfg)
    try:
        conn.execute(
            "INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?,?,?)",
            (job_id, env.name, kind, "running", execd_id or None, path or None, None, None, now, now),
        )
        conn.commit()
    finally:
        conn.close()
    return job_id


def _job_get(cfg: Config, job_id: str) -> dict | None:
    conn = _jobs_db(cfg)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _job_list(cfg: Config, env_name: str) -> list[dict]:
    conn = _jobs_db(cfg)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT * FROM jobs WHERE env=? ORDER BY created DESC LIMIT 100", (env_name,)
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _job_update(cfg: Config, job_id: str, **fields) -> None:
    if not fields:
        return
    sets = ", ".join(f"{k}=?" for k in fields)
    conn = _jobs_db(cfg)
    try:
        conn.execute(f"UPDATE jobs SET {sets}, updated=? WHERE id=?",
                     (*fields.values(), time.time(), job_id))
        conn.commit()
    finally:
        conn.close()


def _result_path(cfg: Config, job_id: str) -> Path:
    d = cfg.bridge_dir / "job_results"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{job_id}.bin"


# --------------------------------------------------------------- execd 调用


def _token(cfg: Config, env: Environment) -> str:
    f = cfg.envs_dir / env.name / "token"
    return f.read_text().strip() if f.is_file() else ""


async def _execd(env: Environment, method: str, path: str, *, json_body=None, content=None, headers=None, params=None):
    cfg = _cfg()
    hdrs = {"X-EXECD-ACCESS-TOKEN": _token(cfg, env), **(headers or {})}
    return await _client.request(
        method, f"http://127.0.0.1:{env.port}/{path.lstrip('/')}",
        json=json_body, content=content, headers=hdrs, params=params,
    )


def _parse_sse(text: str) -> list[dict]:
    events = []
    for line in text.splitlines():
        line = line[6:].strip() if line.startswith("data:") else line.strip()
        if line.startswith("{"):
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return events


def _dig(obj, key):
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            found = _dig(v, key)
            if found is not None:
                return found
    return None


async def _exec_sync(env: Environment, command: str, cwd: str = "", argv=None, timeout_ms: int = 120000) -> dict:
    payload: dict = {"background": False, "timeout": timeout_ms}
    if argv:
        payload["argv"] = argv
    else:
        payload["command"] = command
    if cwd:
        payload["cwd"] = cwd
    resp = await _execd(env, "POST", "command", json_body=payload)
    out, code, err = [], 1, ""
    for ev in _parse_sse(resp.text):
        if ev.get("type") in ("stdout", "stderr"):
            out.append(ev.get("text", ""))
        elif ev.get("type") == "execution_complete":
            code = ev.get("exit_code") or 0
        elif ev.get("type") == "error":
            err = str(ev.get("error"))
    if resp.status_code != 200 and not out:
        err = resp.text[:500]
    return {"exit_code": code, "output": "".join(out), "error": err}


async def _exec_async(env: Environment, command: str, cwd: str = "", argv=None) -> str:
    payload: dict = {"background": True}
    if argv:
        payload["argv"] = argv
    else:
        payload["command"] = command
    if cwd:
        payload["cwd"] = cwd
    resp = await _execd(env, "POST", "command", json_body=payload)
    for ev in _parse_sse(resp.text):
        if ev.get("type") == "init" and ev.get("text"):
            return ev["text"]
    raise RuntimeError(f"execd 未返回任务 id: {resp.text[:300]}")


async def _exec_status(env: Environment, execd_id: str, cursor: int = 0) -> dict:
    st = await _execd(env, "GET", f"command/status/{execd_id}")
    try:
        data = st.json()
    except Exception:
        data = {}
    running = _dig(data, "running")
    exit_code = _dig(data, "exit_code")
    logs = await _execd(env, "GET", f"command/{execd_id}/logs", params={"cursor": cursor})
    next_cursor = int(logs.headers.get("EXECD-COMMANDS-TAIL-CURSOR", cursor) or cursor)
    return {
        "state": "running" if running else "done",
        "running": bool(running),
        "exit_code": exit_code,
        "output": logs.text if logs.status_code == 200 else "",
        "next_cursor": next_cursor,
    }


async def _download_bytes(env: Environment, path: str) -> bytes:
    resp = await _execd(env, "GET", "files/download", params={"path": path})
    if resp.status_code != 200:
        raise RuntimeError(f"download {path}: HTTP {resp.status_code} {resp.text[:300]}")
    if len(resp.content) > MAX_TRANSFER:
        raise RuntimeError(f"文件过大（>{MAX_TRANSFER} 字节），请用异步下载或在容器内处理")
    return resp.content


def _multipart_upload(dest_path: str, data: bytes, filename: str) -> tuple[bytes, str]:
    boundary = "----gta" + secrets.token_hex(12)
    meta = json.dumps({"path": dest_path}).encode()
    body = b"".join([
        f"--{boundary}\r\n".encode(),
        b'Content-Disposition: form-data; name="metadata"; filename="metadata.json"\r\n',
        b"Content-Type: application/json\r\n\r\n", meta, b"\r\n",
        f"--{boundary}\r\n".encode(),
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode(),
        b"Content-Type: application/octet-stream\r\n\r\n", data, b"\r\n",
        f"--{boundary}--\r\n".encode(),
    ])
    return body, f"multipart/form-data; boundary={boundary}"


async def _upload_bytes(env: Environment, dest_path: str, data: bytes) -> None:
    body, ctype = _multipart_upload(dest_path, data, Path(dest_path).name or "file")
    resp = await _execd(env, "POST", "files/upload", content=body, headers={"Content-Type": ctype})
    if resp.status_code != 200:
        raise RuntimeError(f"upload: HTTP {resp.status_code} {resp.text[:300]}")


def _image_mime(data: bytes, path: str = "") -> str:
    if data[:4] == b"\x89PNG":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    ext = Path(path).suffix.lower()
    return {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".gif": "image/gif", ".webp": "image/webp"}.get(ext, "application/octet-stream")


# --------------------------------------------------------------- 鉴权


async def _authorize_mcp(request: Request, body: bytes) -> tuple[Environment | None, str]:
    """签名验证：先按 X-Client-Id 在所有环境里找 key，再验签并登记 nonce。"""
    cfg = _cfg()
    client_id = request.headers.get("X-Client-Id", "")
    ts_raw = request.headers.get("X-Timestamp", "")
    nonce = request.headers.get("X-Nonce", "")
    sig_b64 = request.headers.get("X-Sig", "")
    if not (client_id and ts_raw and nonce and sig_b64):
        return None, "missing headers"

    owner = key = None
    for env in _envs(cfg).values():
        for k in env.active_keys:
            if k.id == client_id:
                owner, key = env, k
    if owner is None or key is None:
        return None, "unknown key"

    try:
        ts = int(ts_raw)
    except ValueError:
        return None, "bad timestamp"
    if abs(time.time() - ts) > 300:
        return None, "timestamp out of window"

    message = keys.canonical(request.method, request.url.path, ts_raw, nonce, body)
    try:
        keys.load_public(key.public_key).verify(keys.b64d(sig_b64), message)
    except Exception:
        return None, "bad signature"

    conn = _db(cfg)
    try:
        conn.execute("DELETE FROM nonces WHERE ts < ?", (int(time.time()) - 600,))
        conn.execute("INSERT INTO nonces (nonce, ts) VALUES (?, ?)", (nonce, ts))
        conn.commit()
    except sqlite3.IntegrityError:
        return None, "replayed nonce"
    finally:
        conn.close()
    return owner, ""


# --------------------------------------------------------------- 工具定义

def _schema(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props, "required": required or []}


TOOLS = [
    {
        "name": "exec_sync",
        "description": "同步执行一条 shell 命令并等它结束，返回 exit_code 与合并输出。适合测试、构建、查文件等短任务。",
        "inputSchema": _schema({
            "command": {"type": "string", "description": "shell 命令字符串（与 argv 二选一）"},
            "argv": {"type": "array", "items": {"type": "string"}, "description": "argv 数组，避免引用问题时用"},
            "cwd": {"type": "string", "description": "工作目录，默认 /projects"},
            "timeout_ms": {"type": "integer", "description": "超时毫秒，默认 120000"},
        }, []),
    },
    {
        "name": "exec_async",
        "description": "异步启动长任务（训练/编译/下载），立即返回 job_id；之后用 job_status 轮询。",
        "inputSchema": _schema({
            "command": {"type": "string"},
            "argv": {"type": "array", "items": {"type": "string"}},
            "cwd": {"type": "string"},
        }, []),
    },
    {
        "name": "job_status",
        "description": "查任务状态。命令任务：返回 state(running/done/error/cancelled)、exit_code、增量输出与 next_cursor（下次带 cursor 继续拉）。传输任务：只返回状态，完成后用 file_result 取内容。",
        "inputSchema": _schema({
            "job_id": {"type": "string"},
            "cursor": {"type": "integer", "description": "增量日志字节偏移，默认 0"},
        }, ["job_id"]),
    },
    {
        "name": "job_list",
        "description": "列出本环境全部任务（含每个任务的状态、类型、创建时间）。",
        "inputSchema": _schema({}),
    },
    {
        "name": "job_kill",
        "description": "终止一个任务（命令任务杀进程；传输任务标记取消，正在跑的传输会丢弃结果）。",
        "inputSchema": _schema({"job_id": {"type": "string"}}, ["job_id"]),
    },
    {
        "name": "file_download_sync",
        "description": "同步下载容器内文件，返回 base64 内容与大小。",
        "inputSchema": _schema({"path": {"type": "string"}}, ["path"]),
    },
    {
        "name": "file_upload_sync",
        "description": "同步上传文件到容器（content_base64 为文件内容的 base64）。",
        "inputSchema": _schema({
            "path": {"type": "string"},
            "content_base64": {"type": "string"},
        }, ["path", "content_base64"]),
    },
    {
        "name": "file_download_async",
        "description": "异步下载容器内文件，返回 job_id；完成后用 file_result 取 base64 内容。小文件直接用同步版。",
        "inputSchema": _schema({"path": {"type": "string"}}, ["path"]),
    },
    {
        "name": "file_upload_async",
        "description": "异步上传文件到容器，返回 job_id；用 job_status 轮询状态，file_result 确认写入大小。",
        "inputSchema": _schema({
            "path": {"type": "string"},
            "content_base64": {"type": "string"},
        }, ["path", "content_base64"]),
    },
    {
        "name": "file_result",
        "description": "取异步传输任务的结果：下载任务返回 base64 内容；上传任务返回写入字节数。未完成时返回当前状态。",
        "inputSchema": _schema({"job_id": {"type": "string"}}, ["job_id"]),
    },
    {
        "name": "image_view",
        "description": "查看容器内图片文件（PNG/JPEG/GIF/WebP），以 MCP 图片内容返回供视觉读取。先用 exec_sync 跑 grim 生成截图，再用本工具看。",
        "inputSchema": _schema({"path": {"type": "string"}}, ["path"]),
    },
]


def _text_result(payload: dict, is_error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
            "isError": is_error}


def _clean_job(row: dict) -> dict:
    return {k: row.get(k) for k in ("id", "kind", "state", "path", "size", "error", "created_at", "execd_id")
            if k in row} | {"created": row.get("created")}


async def _call_tool(env: Environment, name: str, args: dict) -> dict:
    cfg = _cfg()

    if name == "exec_sync":
        if not args.get("command") and not args.get("argv"):
            return _text_result({"error": "command 或 argv 必填"}, True)
        return _text_result(await _exec_sync(
            env, args.get("command", ""), args.get("cwd", "/projects"),
            args.get("argv"), int(args.get("timeout_ms") or 120000)))

    if name == "exec_async":
        execd_id = await _exec_async(env, args.get("command", ""), args.get("cwd", "/projects"), args.get("argv"))
        job_id = _job_new(cfg, env, "exec", execd_id=execd_id)
        return _text_result({"job_id": job_id, "state": "running"})

    if name == "job_status":
        job = _job_get(cfg, args["job_id"])
        if not job or job["env"] != env.name:
            return _text_result({"error": "job not found"}, True)
        if job["kind"] == "exec":
            st = await _exec_status(env, job["execd_id"], int(args.get("cursor") or 0))
            if st["state"] == "done":
                _job_update(cfg, job["id"], state="done", size=None)
            return _text_result({"job_id": job["id"], "kind": "exec", **st})
        return _text_result({"job_id": job["id"], "kind": job["kind"], "state": job["state"],
                             "path": job["path"], "size": job["size"], "error": job["error"]})

    if name == "job_list":
        jobs = [_clean_job(j) for j in _job_list(cfg, env.name)]
        return _text_result({"jobs": jobs})

    if name == "job_kill":
        job = _job_get(cfg, args["job_id"])
        if not job or job["env"] != env.name:
            return _text_result({"error": "job not found"}, True)
        if job["kind"] == "exec" and job["execd_id"]:
            await _execd(env, "DELETE", "command", params={"id": job["execd_id"]})
        _job_update(cfg, job["id"], state="cancelled")
        return _text_result({"job_id": job["id"], "state": "cancelled"})

    if name == "file_download_sync":
        data = await _download_bytes(env, args["path"])
        return _text_result({"path": args["path"], "size": len(data),
                             "content_base64": base64.b64encode(data).decode()})

    if name == "file_upload_sync":
        data = base64.b64decode(args["content_base64"])
        if len(data) > MAX_TRANSFER:
            return _text_result({"error": f"文件过大（>{MAX_TRANSFER}）"}, True)
        await _upload_bytes(env, args["path"], data)
        return _text_result({"path": args["path"], "size": len(data), "state": "done"})

    if name in ("file_download_async", "file_upload_async"):
        kind = "download" if name == "file_download_async" else "upload"
        job_id = _job_new(cfg, env, kind, path=args["path"])

        async def _run():
            try:
                if kind == "download":
                    data = await _download_bytes(env, args["path"])
                    _result_path(cfg, job_id).write_bytes(data)
                    size = len(data)
                else:
                    data = base64.b64decode(args["content_base64"])
                    await _upload_bytes(env, args["path"], data)
                    size = len(data)
                cur = _job_get(cfg, job_id)
                if cur and cur["state"] != "cancelled":
                    _job_update(cfg, job_id, state="done", size=size)
            except Exception as exc:
                cur = _job_get(cfg, job_id)
                if cur and cur["state"] != "cancelled":
                    _job_update(cfg, job_id, state="error", error=str(exc)[:500])

        asyncio.create_task(_run())
        return _text_result({"job_id": job_id, "state": "running", "kind": kind})

    if name == "file_result":
        job = _job_get(cfg, args["job_id"])
        if not job or job["env"] != env.name:
            return _text_result({"error": "job not found"}, True)
        if job["state"] != "done":
            return _text_result({"job_id": job["id"], "state": job["state"], "error": job["error"]})
        if job["kind"] == "download":
            data = _result_path(cfg, job["id"]).read_bytes()
            return _text_result({"job_id": job["id"], "state": "done", "path": job["path"],
                                 "size": len(data), "content_base64": base64.b64encode(data).decode()})
        return _text_result({"job_id": job["id"], "state": "done", "path": job["path"], "size": job["size"]})

    if name == "image_view":
        data = await _download_bytes(env, args["path"])
        mime = _image_mime(data, args["path"])
        if mime == "application/octet-stream":
            return _text_result({"error": f"不支持的图片格式: {args['path']}"}, True)
        return {"content": [{"type": "image", "data": base64.b64encode(data).decode(),
                              "mimeType": mime}], "isError": False}

    return _text_result({"error": f"unknown tool: {name}"}, True)


# --------------------------------------------------------------- JSON-RPC

@app.get("/healthz")
async def healthz() -> dict:
    return {"ok": True, "mode": "mcp", "tools": [t["name"] for t in TOOLS]}


@app.get("/mcp")
async def mcp_get() -> Response:
    # 无状态模式：不支持服务端推送流；按规范返回 405
    return Response(status_code=405)


@app.post("/mcp")
async def mcp_post(request: Request) -> Response:
    body = await request.body()
    env, reason = await _authorize_mcp(request, body)
    _audit(_cfg(), {"ts": time.time(), "env": env.name if env else "",
                    "method": "POST", "path": "/mcp",
                    "client": request.headers.get("X-Client-Id", ""),
                    "ok": env is not None, "reason": reason, "bytes": len(body)})
    if env is None:
        return _deny()

    try:
        msg = json.loads(body)
    except Exception:
        return JSONResponse({"jsonrpc": "2.0", "id": None,
                             "error": {"code": -32700, "message": "parse error"}}, status_code=400)

    method = msg.get("method", "")
    req_id = msg.get("id")

    if method.startswith("notifications/"):
        return Response(status_code=202)

    if method == "initialize":
        client_version = (msg.get("params") or {}).get("protocolVersion", "")
        version = client_version if client_version in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": {
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "gemini-task-agent", "version": "0.1.0"},
        }})

    if method == "ping":
        return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": {}})

    if method == "tools/list":
        return JSONResponse({"jsonrpc": "2.0", "id": req_id,
                             "result": {"tools": TOOLS}})

    if method == "tools/call":
        params = msg.get("params") or {}
        tool = params.get("name", "")
        args = params.get("arguments") or {}
        try:
            result = await _call_tool(env, tool, args)
        except Exception as exc:
            result = _text_result({"error": str(exc)[:1000]}, True)
        return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": result})

    return JSONResponse({"jsonrpc": "2.0", "id": req_id,
                         "error": {"code": -32601, "message": f"method not found: {method}"}})
