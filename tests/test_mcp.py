import asyncio
import base64
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from gemini_task_agent.bridge import oauth
from gemini_task_agent.state import Environment, Key, now


class _Upstream(BaseHTTPRequestHandler):
    store: dict[str, bytes] = {}

    def _send(self, body: bytes, code=200, ctype="text/plain", extra=None):
        self.send_response(code)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("content-length", "0"))
        body = self.rfile.read(length)
        if self.path == "/command":
            payload = json.loads(body or b"{}")
            if payload.get("background"):
                out = b'data: {"type":"init","text":"exec-1"}\n'
            else:
                out = (
                    b'data: {"type":"stdout","text":"hi\\n"}\n'
                    b'data: {"type":"execution_complete","exit_code":0}\n'
                )
            return self._send(out)
        if self.path == "/files/upload":
            m = re.search(rb'"path"\s*:\s*"([^"]+)"', body)
            dest = m.group(1).decode() if m else "/projects/up.bin"
            content = body.split(b"\r\n\r\n")[-1]
            content = content.rsplit(b"\r\n--", 1)[0]
            _Upstream.store[dest] = content
            return self._send(b'{"ok":true}')
        return self._send(b"not found", 404)

    def do_GET(self):
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        if parsed.path.startswith("/command/status/"):
            return self._send(json.dumps({"code": 0, "data": {"running": False, "exit_code": 0}}).encode())
        if re.match(r"^/command/[^/]+/logs$", parsed.path):
            return self._send(b"async-out\n", extra={"EXECD-COMMANDS-TAIL-CURSOR": "10"})
        if parsed.path == "/files/download":
            data = _Upstream.store.get(qs.get("path", [""])[0])
            if data is None:
                return self._send(b"not found", 404)
            return self._send(data, ctype="application/octet-stream")
        return self._send(b"not found", 404)

    def do_DELETE(self):
        return self._send(b'{"ok":true}')

    def log_message(self, *args):
        pass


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
    _Upstream.store.clear()
    server = HTTPServer(("127.0.0.1", 0), _Upstream)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]

    state = tmp_path / "state"
    envs = state / "envs" / "demo"
    envs.mkdir(parents=True)
    (state / "bridge").mkdir(parents=True)
    (envs / "token").write_text("test-token\n")

    from gemini_task_agent import keys

    _priv, pub = keys.new_keypair()
    kid = keys.key_id(pub, "demo", ts=0)
    env = Environment(
        name="demo", image="image", container="gta-demo", port=port,
        project_dir=str(tmp_path / "proj"), created_at=now(),
    )
    env.keys = [Key(id=kid, public_key=pub, created_at=now())]
    env.save(_Config(state))

    cfg = _Config(state)
    client_id, client_secret = oauth.create_client(cfg, "demo")

    monkeypatch.setenv("GTA_STATE_DIR", str(state))
    monkeypatch.setenv("GTA_CONFIG", str(tmp_path / "none.toml"))
    yield client_id, client_secret
    server.shutdown()


def _client():
    from gemini_task_agent.bridge.mcp_app import app

    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://mcp")


async def _get_token(client_id, client_secret):
    async with _client() as client:
        resp = await client.post("/oauth/token", data={
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
        })
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


async def _call(token, method, params=None, req_id=1):
    payload = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        payload["params"] = params
    async with _client() as client:
        return await client.post("/mcp", json=payload,
                                 headers={"Authorization": f"Bearer {token}"})


def _tool_result(resp):
    return json.loads(resp.json()["result"]["content"][0]["text"])


def test_initialize_and_tools_list(env_setup):
    client_id, client_secret = env_setup

    async def go():
        token = await _get_token(client_id, client_secret)
        init = await _call(token, "initialize", {"protocolVersion": "2025-03-26"})
        tools = await _call(token, "tools/list")
        return init, tools

    init, tools = asyncio.run(go())
    assert init.json()["result"]["protocolVersion"] == "2025-03-26"
    names = [t["name"] for t in tools.json()["result"]["tools"]]
    for expected in ("exec_sync", "exec_async", "job_status", "job_list", "job_kill",
                     "file_download_sync", "file_upload_sync",
                     "file_download_async", "file_upload_async",
                     "file_result", "image_view"):
        assert expected in names


def test_exec_sync_and_async_flow(env_setup):
    client_id, client_secret = env_setup

    async def go():
        token = await _get_token(client_id, client_secret)
        sync = await _call(token, "tools/call",
                           {"name": "exec_sync", "arguments": {"command": "echo hi"}})
        start = await _call(token, "tools/call",
                            {"name": "exec_async", "arguments": {"command": "sleep 1; echo done"}})
        job_id = _tool_result(start)["job_id"]
        status = await _call(token, "tools/call",
                             {"name": "job_status", "arguments": {"job_id": job_id, "cursor": 0}})
        jobs = await _call(token, "tools/call", {"name": "job_list", "arguments": {}})
        kill = await _call(token, "tools/call",
                           {"name": "job_kill", "arguments": {"job_id": job_id}})
        return sync, _tool_result(status), _tool_result(jobs), _tool_result(kill)

    sync, status, jobs, kill = asyncio.run(go())
    assert _tool_result(sync)["output"] == "hi\n"
    assert status["state"] == "done" and status["output"] == "async-out\n"
    assert any(j["id"] == status["job_id"] for j in jobs["jobs"])
    assert kill["state"] == "cancelled"


def test_file_sync_async_and_image(env_setup):
    client_id, client_secret = env_setup
    png = b"\x89PNG\r\n\x1a\nfake-png-data"
    b64 = base64.b64encode(png).decode()

    async def go():
        token = await _get_token(client_id, client_secret)
        up = await _call(token, "tools/call", {"name": "file_upload_sync", "arguments": {
            "path": "/projects/demo/pic.png", "content_base64": b64}})
        down = await _call(token, "tools/call", {"name": "file_download_sync", "arguments": {
            "path": "/projects/demo/pic.png"}})
        img = await _call(token, "tools/call", {"name": "image_view", "arguments": {
            "path": "/projects/demo/pic.png"}})
        start = await _call(token, "tools/call", {"name": "file_download_async", "arguments": {
            "path": "/projects/demo/pic.png"}})
        job_id = _tool_result(start)["job_id"]
        result = None
        for _ in range(20):
            r = await _call(token, "tools/call",
                            {"name": "file_result", "arguments": {"job_id": job_id}})
            result = _tool_result(r)
            if result.get("state") == "done":
                break
            await asyncio.sleep(0.1)
        return up, down, img, result

    up, down, img, result = asyncio.run(go())
    assert _tool_result(up)["state"] == "done"
    assert base64.b64decode(_tool_result(down)["content_base64"]) == png
    block = img.json()["result"]["content"][0]
    assert block["type"] == "image" and block["mimeType"] == "image/png"
    assert base64.b64decode(result["content_base64"]) == png


def test_unsigned_rejected_with_www_authenticate(env_setup):
    async def go():
        async with _client() as client:
            return await client.post("/mcp", json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/list"})

    resp = asyncio.run(go())
    assert resp.status_code == 401
    assert "resource_metadata=" in resp.headers.get("www-authenticate", "")


def test_wrong_client_secret_rejected(env_setup):
    client_id, _secret = env_setup

    async def go():
        async with _client() as client:
            return await client.post("/oauth/token", data={
                "grant_type": "client_credentials",
                "client_id": client_id,
                "client_secret": "wrong",
            })

    resp = asyncio.run(go())
    assert resp.status_code == 401
    assert resp.json()["error"] == "invalid_client"


def test_authorization_code_flow_with_pkce(env_setup):
    import base64 as _b64
    import hashlib
    from urllib.parse import parse_qs, urlparse

    client_id, client_secret = env_setup
    verifier = "test-verifier-" + "x" * 32
    challenge = _b64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    redirect_uri = "https://client.example/callback"

    async def go():
        async with _client() as client:
            # 元数据应声明授权端点与 code 流程
            meta = await client.get("/.well-known/oauth-authorization-server")
            assert meta.status_code == 200
            body = meta.json()
            assert body["authorization_endpoint"].endswith("/oauth/authorize")
            assert "code" in body["response_types_supported"]
            assert "S256" in body["code_challenge_methods_supported"]

            # 授权页可打开并显示同意按钮
            page = await client.get("/oauth/authorize", params={
                "response_type": "code", "client_id": client_id,
                "redirect_uri": redirect_uri, "state": "xyz",
                "code_challenge": challenge, "code_challenge_method": "S256",
            })
            assert page.status_code == 200
            assert "同意授权" in page.text

            # 同意 → 302 回调带 code
            approve = await client.post("/oauth/authorize", data={
                "approve": "1", "client_id": client_id,
                "redirect_uri": redirect_uri, "state": "xyz",
                "code_challenge": challenge, "code_challenge_method": "S256",
            }, follow_redirects=False)
            assert approve.status_code == 302
            loc = urlparse(approve.headers["location"])
            params = parse_qs(loc.query)
            assert params["state"] == ["xyz"]
            code = params["code"][0]

            # 换 token（授权码 + PKCE verifier + secret）
            tok = await client.post("/oauth/token", data={
                "grant_type": "authorization_code", "code": code,
                "redirect_uri": redirect_uri, "code_verifier": verifier,
                "client_id": client_id, "client_secret": client_secret,
            })
            assert tok.status_code == 200, tok.text
            data = tok.json()
            assert data["access_token"] and data["refresh_token"]

            # refresh 轮换拿到新 access_token
            refreshed = await client.post("/oauth/token", data={
                "grant_type": "refresh_token",
                "refresh_token": data["refresh_token"],
                "client_id": client_id, "client_secret": client_secret,
            })
            assert refreshed.status_code == 200, refreshed.text
            new_token = refreshed.json()["access_token"]

            # 新 token 能列工具
            tools = await client.post("/mcp", json={
                "jsonrpc": "2.0", "id": 9, "method": "tools/list"},
                headers={"Authorization": f"Bearer {new_token}"})
            assert tools.status_code == 200
            return tools

    tools = asyncio.run(go())
    assert tools.json()["result"]["tools"]


def test_metadata_uses_forwarded_https_origin(env_setup):
    async def go():
        async with _client() as client:
            return await client.get(
                "/.well-known/oauth-protected-resource",
                headers={"X-Forwarded-Proto": "https",
                         "X-Forwarded-Host": "agent.example.ts.net"})

    resp = asyncio.run(go())
    assert resp.json()["resource"] == "https://agent.example.ts.net/mcp"
    assert resp.json()["authorization_servers"] == ["https://agent.example.ts.net"]


def test_openid_configuration_alias(env_setup):
    async def go():
        async with _client() as client:
            return await client.get("/.well-known/openid-configuration")

    resp = asyncio.run(go())
    assert resp.status_code == 200
    assert resp.json()["authorization_endpoint"].endswith("/oauth/authorize")
