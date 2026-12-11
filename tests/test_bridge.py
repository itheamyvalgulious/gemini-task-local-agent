import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
import pytest

from gemini_task_agent import keys
from gemini_task_agent.state import Environment, Key, now


class _Upstream(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("content-length", "0"))
        body = self.rfile.read(length)
        payload = json.dumps(
            {
                "echo": body.decode(),
                "path": self.path,
                "token": self.headers.get("X-EXECD-ACCESS-TOKEN"),
            }
        ).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


@pytest.fixture()
def env_setup(tmp_path, monkeypatch):
    server = HTTPServer(("127.0.0.1", 0), _Upstream)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]

    state = tmp_path / "state"
    envs = state / "envs" / "demo"
    envs.mkdir(parents=True)
    (state / "bridge").mkdir(parents=True)
    (envs / "token").write_text("test-token\n")

    priv, pub = keys.new_keypair()
    kid = keys.key_id(pub, "demo", ts=0)

    env = Environment(
        name="demo",
        image="image",
        container="gta-demo",
        port=port,
        project_dir=str(tmp_path / "proj"),
        created_at=now(),
    )
    env.keys = [Key(id=kid, public_key=pub, created_at=now())]
    env.save(_Config(state))

    monkeypatch.setenv("GTA_STATE_DIR", str(state))
    monkeypatch.setenv("GTA_CONFIG", str(tmp_path / "none.toml"))
    yield priv, kid, port
    server.shutdown()


class _Config:
    """最小 Config 替身，只用于 Environment.save 的路径。"""

    def __init__(self, state):
        self.state_dir = state

    @property
    def envs_dir(self):
        return self.state_dir / "envs"


def _client():
    from gemini_task_agent.bridge.app import app

    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://bridge")


def test_signed_request_passes(env_setup):
    priv, kid, _ = env_setup
    body = b'{"command":"echo hi"}'
    headers = keys.sign_request(priv, "POST", "/e/demo/command", body)
    headers["X-Client-Id"] = kid

    async def go():
        async with _client() as c:
            return await c.post("/e/demo/command", content=body, headers=headers)

    resp = asyncio.run(go())
    assert resp.status_code == 200
    assert resp.json()["echo"] == body.decode()
    assert resp.json()["token"] == "test-token"


def test_replay_rejected(env_setup):
    priv, kid, _ = env_setup
    body = b"{}"
    headers = keys.sign_request(priv, "POST", "/e/demo/command", body)
    headers["X-Client-Id"] = kid

    async def go():
        async with _client() as c:
            first = await c.post("/e/demo/command", content=body, headers=headers)
            second = await c.post("/e/demo/command", content=body, headers=headers)
            return first, second

    first, second = asyncio.run(go())
    assert first.status_code == 200
    assert second.status_code == 401


def test_unknown_key_rejected(env_setup):
    priv, _, _ = env_setup
    headers = keys.sign_request(priv, "POST", "/e/demo/command", b"{}")
    headers["X-Client-Id"] = "nope"

    async def go():
        async with _client() as c:
            return await c.post("/e/demo/command", content=b"{}", headers=headers)

    assert asyncio.run(go()).status_code == 401
