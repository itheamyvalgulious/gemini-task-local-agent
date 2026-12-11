"""python -m gemini_task_agent.bridge"""

from __future__ import annotations

import uvicorn

from ..context import load


def main() -> None:
    cfg = load()
    uvicorn.run(
        "gemini_task_agent.bridge.app:app",
        host=cfg.bridge_host,
        port=cfg.bridge_port,
        log_level="info",
        access_log=False,
        proxy_headers=False,
    )


if __name__ == "__main__":
    main()
