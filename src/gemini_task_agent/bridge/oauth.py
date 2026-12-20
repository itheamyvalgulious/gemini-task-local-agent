"""MCP 的 OAuth 认证存储：client_id/client_secret 预置 + Bearer 访问令牌。

设计（MCP 规范的 authorization 部分）：
- 客户端凭据由 `gta edit <env> --mcp-client` 事前签发，不做开放注册（防任意人自注册绑环境）；
- POST /oauth/token 用 grant_type=client_credentials 换取 access_token（默认 1 小时）；
- /mcp 只认 Authorization: Bearer <access_token>，令牌在库里只存哈希；
- 每个 client 只绑定一个环境，令牌的 env 由 client 记录决定，不由请求方声明。

REST bridge 模式继续用 Ed25519 签名，与本模块无关。
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sqlite3
import time
from pathlib import Path

from ..context import Config

TOKEN_TTL = 3600


def _db(cfg: Config) -> sqlite3.Connection:
    cfg.bridge_dir.mkdir(parents=True, exist_ok=True)
    db_path = cfg.bridge_dir / "oauth.db"
    conn = sqlite3.connect(db_path)
    if os.geteuid() == 0:
        # CLI 以 root 运行时建的文件必须交还给 agent_user，否则常驻服务（agentdev）写不进去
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
    conn.execute(
        """CREATE TABLE IF NOT EXISTS mcp_clients (
            client_id TEXT PRIMARY KEY, secret_hash TEXT, salt TEXT,
            env TEXT, label TEXT, enabled INTEGER, created REAL
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS oauth_codes (
            code_hash TEXT PRIMARY KEY, client_id TEXT, env TEXT,
            redirect_uri TEXT, code_challenge TEXT, challenge_method TEXT,
            expires_at REAL, used INTEGER
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS mcp_refresh (
            token_hash TEXT PRIMARY KEY, client_id TEXT, env TEXT,
            expires_at REAL, revoked INTEGER
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS mcp_tokens (
            token_hash TEXT PRIMARY KEY, client_id TEXT, env TEXT,
            expires_at REAL, created REAL, revoked INTEGER
        )"""
    )
    return conn


def _hash(secret: str, salt: str) -> str:
    return hashlib.sha256(f"{salt}:{secret}".encode()).hexdigest()


def create_client(cfg: Config, env_name: str, label: str = "") -> tuple[str, str]:
    """生成 client_id + client_secret，返回 (client_id, 明文 secret，仅此一次展示）。"""
    client_id = f"{env_name}-{secrets.token_hex(4)}"
    secret = secrets.token_urlsafe(32)
    salt = secrets.token_hex(16)
    conn = _db(cfg)
    try:
        conn.execute(
            "INSERT INTO mcp_clients VALUES (?,?,?,?,?,?,?)",
            (client_id, _hash(secret, salt), salt, env_name, label, 1, time.time()),
        )
        conn.commit()
    finally:
        conn.close()
    return client_id, secret


def verify_client(cfg: Config, client_id: str, secret: str) -> dict | None:
    conn = _db(cfg)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM mcp_clients WHERE client_id=?", (client_id,)).fetchone()
        if not row or not row["enabled"]:
            return None
        if not hmac.compare_digest(_hash(secret, row["salt"]), row["secret_hash"]):
            return None
        return dict(row)
    finally:
        conn.close()


def issue_token(cfg: Config, client: dict) -> tuple[str, int]:
    token = secrets.token_urlsafe(32)
    expires = time.time() + TOKEN_TTL
    conn = _db(cfg)
    try:
        conn.execute(
            "INSERT INTO mcp_tokens VALUES (?,?,?,?,?,0)",
            (hashlib.sha256(token.encode()).hexdigest(), client["client_id"],
             client["env"], expires, time.time()),
        )
        conn.commit()
    finally:
        conn.close()
    return token, TOKEN_TTL


def verify_token(cfg: Config, token: str) -> dict | None:
    """返回 {client_id, env, expires_at}，无效/过期返回 None。"""
    conn = _db(cfg)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM mcp_tokens WHERE token_hash=?",
            (hashlib.sha256(token.encode()).hexdigest(),),
        ).fetchone()
        if not row or row["revoked"] or row["expires_at"] < time.time():
            return None
        return {"client_id": row["client_id"], "env": row["env"],
                "expires_at": row["expires_at"]}
    finally:
        conn.close()


def get_client(cfg: Config, client_id: str) -> dict | None:
    """按 id 取启用中的 client（不验 secret，供授权页展示用）。"""
    conn = _db(cfg)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM mcp_clients WHERE client_id=? AND enabled=1",
            (client_id,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def revoke_client(cfg: Config, client_id: str) -> bool:
    conn = _db(cfg)
    try:
        cur = conn.execute(
            "UPDATE mcp_clients SET enabled=0 WHERE client_id=?", (client_id,))
        conn.execute(
            "UPDATE mcp_tokens SET revoked=1 WHERE client_id=?", (client_id,))
        conn.execute(
            "UPDATE mcp_refresh SET revoked=1 WHERE client_id=?", (client_id,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def list_clients(cfg: Config, env_name: str) -> list[dict]:
    conn = _db(cfg)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT client_id, env, label, enabled, created FROM mcp_clients WHERE env=?",
            (env_name,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


CODE_TTL = 600
REFRESH_TTL = 30 * 86400


def create_code(cfg: Config, client: dict, redirect_uri: str,
                challenge: str = "", method: str = "plain") -> str:
    code = secrets.token_urlsafe(32)
    conn = _db(cfg)
    try:
        conn.execute(
            "INSERT INTO oauth_codes VALUES (?,?,?,?,?,?,?,0)",
            (hashlib.sha256(code.encode()).hexdigest(), client["client_id"],
             client["env"], redirect_uri, challenge or "", method or "plain",
             time.time() + CODE_TTL),
        )
        conn.commit()
    finally:
        conn.close()
    return code


def consume_code(cfg: Config, code: str, client_id: str, redirect_uri: str,
                 verifier: str = "") -> dict | None:
    """校验并消费授权码（一次性）。PKCE S256/plain 在此验证。"""
    conn = _db(cfg)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM oauth_codes WHERE code_hash=?",
            (hashlib.sha256(code.encode()).hexdigest(),),
        ).fetchone()
        if not row or row["used"] or row["expires_at"] < time.time():
            return None
        if row["client_id"] != client_id or row["redirect_uri"] != redirect_uri:
            return None
        if row["code_challenge"]:
            if row["challenge_method"] == "S256":
                import base64 as _b64

                digest = hashlib.sha256(verifier.encode()).digest()
                computed = _b64.urlsafe_b64encode(digest).rstrip(b"=").decode()
                if not hmac.compare_digest(computed, row["code_challenge"]):
                    return None
            elif not hmac.compare_digest(verifier, row["code_challenge"]):
                return None
        conn.execute("UPDATE oauth_codes SET used=1 WHERE code_hash=?",
                     (hashlib.sha256(code.encode()).hexdigest(),))
        conn.commit()
        return {"client_id": row["client_id"], "env": row["env"]}
    finally:
        conn.close()


def issue_refresh(cfg: Config, client_id: str, env: str) -> str:
    token = secrets.token_urlsafe(32)
    conn = _db(cfg)
    try:
        conn.execute(
            "INSERT INTO mcp_refresh VALUES (?,?,?,?,0)",
            (hashlib.sha256(token.encode()).hexdigest(), client_id, env,
             time.time() + REFRESH_TTL),
        )
        conn.commit()
    finally:
        conn.close()
    return token


def rotate_refresh(cfg: Config, token: str, client_id: str) -> dict | None:
    """校验并轮换 refresh token，成功返回 {client 本身, new_refresh}，旧的作废。"""
    conn = _db(cfg)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM mcp_refresh WHERE token_hash=?",
            (hashlib.sha256(token.encode()).hexdigest(),),
        ).fetchone()
        if not row or row["revoked"] or row["expires_at"] < time.time():
            return None
        if row["client_id"] != client_id:
            return None
        conn.execute("UPDATE mcp_refresh SET revoked=1 WHERE token_hash=?",
                     (hashlib.sha256(token.encode()).hexdigest(),))
        conn.commit()
        new_refresh = issue_refresh(cfg, client_id, row["env"])
        return {"client_id": client_id, "env": row["env"], "refresh_token": new_refresh}
    finally:
        conn.close()
