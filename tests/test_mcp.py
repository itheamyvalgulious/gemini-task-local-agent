import asyncio
import base64
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from gemini_task_agent import keys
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
            # 文件内容在最后一个双 CRLF 之后、结尾 boundary 之前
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

    priv, pub = keys.new_keypair()
    kid = keys.key_id(pub, "demo", ts=0)
    env = Environment(
        name="demo", image="image", container="gta-demo", port=port,
        project_dir=str(tmp_path / "proj"), created_at=now(),
    )
    env.keys = [Key(id=kid, public_key=pub, created_at=now())]
    env.save(_Config(state))

    monkeypatch.setenv("GTA_STATE_DIR", str(state))
    monkeypatch.setenv("GTA_CONFIG", str(tmp_path / "none.toml"))
    yield priv, kid
    server.shutdown()


def _client():
    from gemini_task_agent.bridge.mcp_app import app

    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://mcp")


def _signed(priv, kid, payload: dict):
    body = json.dumps(payload).encode()
    headers = keys.sign_request(priv, "POST", "/mcp", body)
    headers["X-Client-Id"] = kid
    headers["Content-Type"] = "application/json"
    return body, headers


async def _call(priv, kid, method, params=None, req_id=1):
    payload = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        payload["params"] = params
    body, headers = _signed(priv, kid, payload)
    async with _client() as client:
        return await client.post("/mcp", content=body, headers=headers)


def _tool_result(resp):
    data = resp.json()["result"]
    return json.loads(data["content"][0]["text"])


def test_initialize_and_tools_list(env_setup):
    priv, kid = env_setup

    async def go():
        init = await _call(priv, kid, "initialize", {"protocolVersion": "2025-03-26"})
        tools = await _call(priv, kid, "tools/list")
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
    priv, kid = env_setup

    async def go():
        sync = await _call(priv, kid, "tools/call",
                           {"name": "exec_sync", "arguments": {"command": "echo hi"}})
        start = await _call(priv, kid, "tools/call",
                            {"name": "exec_async", "arguments": {"command": "sleep 1; echo done"}})
        job_id = _tool_result(start)["job_id"]
        status = await _call(priv, kid, "tools/call",
                             {"name": "job_status", "arguments": {"job_id": job_id, "cursor": 0}})
        jobs = await _call(priv, kid, "tools/call", {"name": "job_list", "arguments": {}})
        kill = await _call(priv, kid, "tools/call",
                           {"name": "job_kill", "arguments": {"job_id": job_id}})
        return sync, _tool_result(status), _tool_result(jobs), _tool_result(kill)

    sync, status, jobs, kill = asyncio.run(go())
    assert _tool_result(sync)["output"] == "hi\n"
    assert status["state"] == "done" and status["output"] == "async-out\n"
    assert any(j["id"] == status["job_id"] for j in jobs["jobs"])
    assert kill["state"] == "cancelled"


def test_file_sync_async_and_image(env_setup):
    priv, kid = env_setup
    png = b"\x89PNG\r\n\x1a\nfake-png-data"
    b64 = base64.b64encode(png).decode()

    async def go():
        up = await _call(priv, kid, "tools/call", {"name": "file_upload_sync", "arguments": {
            "path": "/projects/demo/pic.png", "content_base64": b64}})
        down = await _call(priv, kid, "tools/call", {"name": "file_download_sync", "arguments": {
            "path": "/projects/demo/pic.png"}})
        img = await _call(priv, kid, "tools/call", {"name": "image_view", "arguments": {
            "path": "/projects/demo/pic.png"}})
        start = await _call(priv, kid, "tools/call", {"name": "file_download_async", "arguments": {
            "path": "/projects/demo/pic.png"}})
        job_id = _tool_result(start)["job_id"]
        result = None
        for _ in range(20):
            r = await _call(priv, kid, "tools/call",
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


def test_unsigned_rejected(env_setup):
    async def go():
        async with _client() as client:
            return await client.post("/mcp", json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/list"})

    assert asyncio.run(go()).status_code == 401
