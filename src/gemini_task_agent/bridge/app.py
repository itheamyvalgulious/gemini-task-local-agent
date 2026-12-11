"""bridge：对外的唯一入口（只绑回环，由隧道暴露）。

职责：
1. 验签（Ed25519 + 时间戳窗口 + nonce 去重 + body hash）
2. 依据路径前缀 /e/<env>/ 反代到该环境容器的 127.0.0.1:<port>
3. 审计
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from .. import keys
from ..context import Config, load
from ..state import Environment, list_envs

MAX_SKEW = 300
app = FastAPI(title="gemini-task-bridge", docs_url=None, redoc_url=None)
_client = httpx.AsyncClient(timeout=httpx.Timeout(connect=5, read=None, write=30, pool=5))


def _cfg() -> Config:
    return load()


def _envs(cfg: Config) -> dict[str, Environment]:
    return {e.name: e for e in list_envs(cfg)}


def _db(cfg: Config) -> sqlite3.Connection:
    cfg.bridge_dir.mkdir(parents=True, exist_ok=True)
    db_path = cfg.bridge_dir / "nonces.db"
    conn = sqlite3.connect(db_path)
    if os.geteuid() == 0:
        try:
            import pwd

            pw = pwd.getpwnam(cfg.agent_user)
            for suffix in ("", "-wal", "-shm", "-journal"):
                target = Path(str(db_path) + suffix)
                if target.exists():
                    os.chown(target, pw.pw_uid, pw.pw_gid)
                    target.chmod(0o640)
        except Exception:
            pass
    conn.execute("CREATE TABLE IF NOT EXISTS nonces (nonce TEXT PRIMARY KEY, ts INTEGER)")
    return conn


def _audit(cfg: Config, record: dict) -> None:
    cfg.bridge_dir.mkdir(parents=True, exist_ok=True)
    with (cfg.bridge_dir / "audit.jsonl").open("a") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def _deny(status: int = 401, reason: str = "unauthorized") -> JSONResponse:
    # 统一响应，不泄露细节
    return JSONResponse({"error": reason}, status_code=status)


async def _authorize(request: Request, env: Environment, body: bytes) -> tuple[bool, str]:
    cfg = _cfg()
    client_id = request.headers.get("X-Client-Id", "")
    ts_raw = request.headers.get("X-Timestamp", "")
    nonce = request.headers.get("X-Nonce", "")
    sig_b64 = request.headers.get("X-Sig", "")
    if not (client_id and ts_raw and nonce and sig_b64):
        return False, "missing headers"

    key = next((k for k in env.active_keys if k.id == client_id), None)
    if key is None:
        return False, "unknown key"

    try:
        ts = int(ts_raw)
    except ValueError:
        return False, "bad timestamp"
    if abs(time.time() - ts) > MAX_SKEW:
        return False, "timestamp out of window"

    message = keys.canonical(request.method, request.url.path, ts_raw, nonce, body)
    try:
        pub = keys.load_public(key.public_key)
        pub.verify(keys.b64d(sig_b64), message)
    except Exception:
        return False, "bad signature"

    conn = _db(cfg)
    try:
        conn.execute("DELETE FROM nonces WHERE ts < ?", (int(time.time()) - MAX_SKEW * 2,))
        conn.execute("INSERT INTO nonces (nonce, ts) VALUES (?, ?)", (nonce, ts))
        conn.commit()
    except sqlite3.IntegrityError:
        return False, "replayed nonce"
    finally:
        conn.close()
    return True, ""


@app.get("/healthz")
async def healthz() -> dict:
    return {"ok": True}


@app.get("/v1/envs")
async def envs_endpoint(request: Request) -> Response:
    """列出环境（需要针对任一环境签名，防止公网枚举）。"""
    cfg = _cfg()
    for env in _envs(cfg).values():
        ok, _ = await _authorize(request, env, b"")
        if ok:
            return JSONResponse(
                [
                    {
                        "name": e.name,
                        "enabled": e.enabled,
                        "container": e.container,
                        "keys": [k.id for k in e.active_keys],
                    }
                    for e in _envs(cfg).values()
                ]
            )
    return _deny()


@app.api_route(
    "/e/{env_name}/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
)
async def proxy(env_name: str, path: str, request: Request) -> Response:
    cfg = _cfg()
    env = _envs(cfg).get(env_name)
    if env is None or not env.enabled:
        return _deny(404, "no such env")

    body = await request.body()
    ok, reason = await _authorize(request, env, body)
    _audit(
        cfg,
        {
            "ts": time.time(),
            "env": env_name,
            "method": request.method,
            "path": request.url.path,
            "client": request.headers.get("X-Client-Id", ""),
            "ok": ok,
            "reason": reason,
            "bytes": len(body),
        },
    )
    if not ok:
        return _deny()

    upstream = f"http://127.0.0.1:{env.port}/{path}"
    token_file = cfg.envs_dir / env.name / "token"
    if not token_file.is_file():
        return JSONResponse({"error": "sandbox token missing"}, status_code=500)
    headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in {"host", "x-client-id", "x-timestamp", "x-nonce", "x-sig", "content-length"}
    }
    headers["X-EXECD-ACCESS-TOKEN"] = token_file.read_text().strip()
    try:
        req = _client.build_request(request.method, upstream, headers=headers, content=body, params=request.query_params)
        resp = await _client.send(req, stream=True)
    except httpx.HTTPError:
        return JSONResponse({"error": "sandbox unreachable"}, status_code=502)

    async def stream():
        try:
            async for chunk in resp.aiter_raw():
                yield chunk
        finally:
            await resp.aclose()

    return StreamingResponse(
        stream(),
        status_code=resp.status_code,
        media_type=resp.headers.get("content-type", "application/octet-stream"),
        headers={
            k: v
            for k, v in resp.headers.items()
            if k.lower() not in {"content-length", "transfer-encoding", "connection"}
        },
    )
