"""双模式组合应用：同一端口同时提供 REST 反代与 MCP 接口。

由 `gta run --mode both` 启用（bridge/__main__.py 按 service_mode 选择）。
两个子应用共用同一批环境、公钥与隧道配置，鉴权互不影响：
- REST 路径（/e/<env>/...）走 Ed25519 签名；
- MCP 路径（/mcp、/oauth/*）走 OAuth Bearer。
"""

from __future__ import annotations

from fastapi import FastAPI

from gemini_task_agent.bridge.app import app as _rest_app
from gemini_task_agent.bridge.mcp_app import app as _mcp_app

app = FastAPI(title="gemini-task-both", docs_url=None, redoc_url=None)


@app.get("/healthz")
async def healthz() -> dict:
    return {"ok": True, "mode": "both"}


# 先挂 MCP 再挂 REST；/healthz 已在上面注册，子应用的同名路由不会覆盖它
app.include_router(_mcp_app.router)
app.include_router(_rest_app.router)
