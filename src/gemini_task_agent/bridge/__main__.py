"""python -m gemini_task_agent.bridge"""

from __future__ import annotations

import uvicorn

from ..context import load


def main() -> None:
    cfg = load()
    app_path = {
        "mcp": "gemini_task_agent.bridge.mcp_app:app",
        "both": "gemini_task_agent.bridge.combined_app:app",
    }.get(cfg.service_mode, "gemini_task_agent.bridge.app:app")
    uvicorn.run(
        app_path,
        host=cfg.bridge_host,
        port=cfg.bridge_port,
        log_level="info",
        access_log=False,
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1",
    )


if __name__ == "__main__":
    main()
