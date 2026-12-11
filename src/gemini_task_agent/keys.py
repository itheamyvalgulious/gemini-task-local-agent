"""Ed25519 密钥生成与签名工具。

私钥只以 PEM 形式写进调用者的家目录（0600），不写入 state_dir。
公钥以 raw 32 字节的 base64 存进环境配置，便于 bridge 直接验签。
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)


def b64e(data: bytes) -> str:
    return base64.b64encode(data).decode()


def b64d(text: str) -> bytes:
    return base64.b64decode(text)


def new_keypair() -> tuple[Ed25519PrivateKey, str]:
    """生成密钥对，返回 (私钥对象, 公钥 base64)。"""
    priv = Ed25519PrivateKey.generate()
    pub_raw = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return priv, b64e(pub_raw)


def private_pem(priv: Ed25519PrivateKey) -> bytes:
    return priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


def load_private(path: Path) -> Ed25519PrivateKey:
    key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError(f"不是 Ed25519 私钥: {path}")
    return key


def load_public(pub_b64: str) -> Ed25519PublicKey:
    return Ed25519PublicKey.from_public_bytes(b64d(pub_b64))


def public_pem(pub_b64: str) -> bytes:
    return load_public(pub_b64).public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )


def key_id(pub_b64: str, name: str, ts: int | None = None) -> str:
    """Key ID：<env>-<日期>-<公钥指纹前 8 位>；用于吊销与审计。"""
    if ts is None:
        ts = int(time.time())
    fp = hashlib.sha256(b64d(pub_b64)).hexdigest()[:8]
    return f"{name}-{time.strftime('%Y%m%d', time.gmtime(ts))}-{fp}"


def write_private(path: Path, priv: Ed25519PrivateKey) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(private_pem(priv))
    path.chmod(0o600)


def canonical(method: str, path: str, timestamp: str, nonce: str, body: bytes) -> bytes:
    """签名规范串：METHOD \n PATH \n TIMESTAMP \n NONCE \n HEX(SHA256(body))。"""
    body_hash = hashlib.sha256(body).hexdigest()
    return f"{method.upper()}\n{path}\n{timestamp}\n{nonce}\n{body_hash}".encode()


def sign_request(priv: Ed25519PrivateKey, method: str, path: str, body: bytes = b"") -> dict[str, str]:
    ts = str(int(time.time()))
    nonce = secrets.token_hex(16)
    sig = priv.sign(canonical(method, path, ts, nonce, body))
    return {
        "X-Timestamp": ts,
        "X-Nonce": nonce,
        "X-Sig": b64e(sig),
    }


def pretty_key_report(env: str, kid: str, priv_path: Path, pub_b64: str) -> str:
    return json.dumps(
        {
            "env": env,
            "key_id": kid,
            "private_key": str(priv_path),
            "public_key": pub_b64,
            "usage": "见 docs/CLIENT.md：把 private_key 复制到 Task VM 的 key.pem（chmod 600）",
        },
        ensure_ascii=False,
        indent=2,
    )
