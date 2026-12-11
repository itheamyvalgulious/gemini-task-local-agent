import asyncio

import httpx
import pytest

from gemini_task_agent.state import Environment, Key, now


class _Config:
    def __init__(self, state):
        self.state_dir = state

    @property
    def envs_dir(self):
        return self.state_dir / "envs"

    @property
    def bridge_dir(self):
        return self.state_dir / "bridge"


@pytest.fixture()
def env_setup(tmp_path, monkeypatch):
    from gemini_task_agent import keys

    state = tmp_path / "state"
    envs = state / "envs" / "demo"
    envs.mkdir(parents=True)
    (state / "bridge").mkdir(parents=True)
    (envs / "token").write_text("test-token\n")

    _priv, pub = keys.new_keypair()
    kid = keys.key_id(pub, "demo", ts=0)
    env = Environment(name="demo", image="image", container="gta-demo", port=44899,
                      project_dir=str(tmp_path / "proj"), created_at=now())
    env.keys = [Key(id=kid, public_key=pub, created_at=now())]
    env.save(_Config(state))

    monkeypatch.setenv("GTA_STATE_DIR", str(state))
    monkeypatch.setenv("GTA_CONFIG", str(tmp_path / "none.toml"))
    yield


def _client():
    from gemini_task_agent.bridge.combined_app import app

    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://both")


def test_both_mode_healthz(env_setup):
    async def go():
        async with _client() as c:
            return await c.get("/healthz")

    resp = asyncio.run(go())
    assert resp.json() == {"ok": True, "mode": "both"}


def test_both_mode_rest_and_mcp_routes_present(env_setup):
    async def go():
        async with _client() as c:
            rest = await c.post("/e/demo/command", json={})
            mcp = await c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            meta = await c.get("/.well-known/oauth-protected-resource")
            return rest, mcp, meta

    rest, mcp, meta = asyncio.run(go())
    assert rest.status_code == 401          # REST 路由在（未签名被拒，而非 404）
    assert mcp.status_code == 401           # MCP 路由在（无 Bearer 被拒）
    assert meta.status_code == 200          # OAuth 元数据在
