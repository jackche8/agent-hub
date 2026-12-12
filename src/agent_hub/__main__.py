import argparse
import os
from contextlib import closing
from pathlib import Path

from .biz.service import Service
from .biz.transport import http_app, mcp_server
from .logic.common import Paths
from .logic.sessions import Sessions


def main():
    parser = argparse.ArgumentParser(prog="agent-hub")
    parser.add_argument("mode", choices=("mcp", "serve"))
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--data-dir", type=Path, default=Path.home() / ".local/state/agent-hub")
    parser.add_argument("--port", type=int, default=4320)
    args = parser.parse_args()
    if os.getenv("AGENT_HUB_CHILD"):
        parser.error("禁止以 Agent 工具递归启动 agent-hub")
    if args.port == 4319:
        parser.error("4319 已保留给旧服务")
    os.umask(0o077)
    with closing(Sessions(Paths(args.project, args.data_dir))) as store:
        service = Service(store)
        if args.mode == "mcp":
            mcp_server(service).run(transport="stdio")
        else:
            import uvicorn

            uvicorn.run(
                http_app(service),
                host="127.0.0.1",
                port=args.port,
                log_level="warning",
                timeout_graceful_shutdown=2,
                access_log=False,
            )


if __name__ == "__main__":
    main()
