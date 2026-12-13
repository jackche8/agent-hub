import argparse
import asyncio
import os
import sys
from contextlib import closing
from pathlib import Path

from .biz.service import Service
from .biz.transport import http_app, mcp_server
from .logic.common import HubError, Paths
from .logic.desktop import confirm_desktop
from .logic.sessions import Sessions


def main(*, confirm=confirm_desktop):
    parser = argparse.ArgumentParser(prog="agent-hub")
    parser.add_argument("mode", choices=("mcp", "serve", "sync-roles"))
    parser.add_argument("--check", action="store_true", help="预览全局角色差异")
    conflicts = parser.add_mutually_exclusive_group()
    conflicts.add_argument(
        "--accept-existing", action="store_true", help="核对后采用安装的角色正文"
    )
    conflicts.add_argument("--keep-custom", action="store_true", help="跳过手动修改或删除的角色")
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--data-dir", type=Path, default=Path.home() / ".local/state/agent-hub")
    parser.add_argument("--port", type=int, default=4320)
    args = parser.parse_args()
    if os.getenv("AGENT_HUB_CHILD"):
        parser.error("禁止以 Agent 工具递归启动 agent-hub")
    if (args.check or args.accept_existing or args.keep_custom) and args.mode != "sync-roles":
        parser.error("角色同步选项只能用于 sync-roles")
    if args.port == 4319:
        parser.error("4319 已保留给旧服务")
    os.umask(0o077)
    with closing(Sessions(Paths(args.project, args.data_dir))) as store:
        service = Service(store, confirm)
        if args.mode == "sync-roles":
            try:
                report = asyncio.run(
                    service.sync_roles_report(
                        check=args.check,
                        accept_existing=args.accept_existing,
                        keep_custom=args.keep_custom,
                    )
                )
            except HubError as exc:
                parser.error(f"{exc.code}: {exc}")
            changed = report["changed"]
            conflicts = report["conflicts"]
            skipped_widening = report["skipped_widening"]
            if conflicts and not args.accept_existing:
                names = "、".join(conflicts)
                if not args.keep_custom:
                    parser.error("保留手动修改，整批未同步。请核对全局角色 " + names)
                print("已跳过自定义或移除的 Hub 全局角色 " + names, file=sys.stderr)
            if skipped_widening:
                names = "、".join(skipped_widening)
                detail = "；".join(
                    f"{name}: {'、'.join(items)}" for name, items in skipped_widening.items()
                )
                print(
                    f"已跳过需要确认权限放宽的全局角色 {names}（{detail}），已保留原状态。"
                    "如需同步请不带 --keep-custom 手动运行 agent-hub sync-roles",
                    file=sys.stderr,
                )
            if changed:
                print(("待同步 " if args.check else "已同步 ") + "、".join(changed))
            return
        try:
            asyncio.run(service.access.register(store.paths))
        except HubError as exc:
            parser.error(f"{exc.code}: {exc}")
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
