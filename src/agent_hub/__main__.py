import argparse
import asyncio
import fcntl
import os
import socket
import sys
from contextlib import closing, suppress
from pathlib import Path

from .biz.events import EventBus
from .biz.mcp_bridge import mcp_bridge_server
from .biz.runner import DEFAULT_IDLE_MINUTES, Runner
from .biz.service import Service
from .biz.transport import http_app
from .logic.common import HubError, Paths
from .logic.desktop import confirm_desktop
from .logic.sessions import Sessions


def _acquire_serve_lock(data_dir: Path) -> int:
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = data_dir / "serve.lock"
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        raise HubError(
            "SERVICE_ALREADY_RUNNING", f"已有另一实例占用数据目录锁：{lock_path}"
        ) from exc
    return fd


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
    parser.add_argument(
        "--idle-minutes",
        type=float,
        default=DEFAULT_IDLE_MINUTES,
        help="空闲常驻 CLI 进程回收分钟数，0 表示不回收",
    )
    parser.add_argument(
        "--no-autostart",
        action="store_true",
        help="mcp 模式下禁止自动拉起 agent-hub.service",
    )
    args = parser.parse_args()
    if os.getenv("AGENT_HUB_CHILD"):
        parser.error("禁止以 Agent 工具递归启动 agent-hub")
    if (args.check or args.accept_existing or args.keep_custom) and args.mode != "sync-roles":
        parser.error("角色同步选项只能用于 sync-roles")
    if args.no_autostart and args.mode != "mcp":
        parser.error("--no-autostart 只能用于 mcp")
    if args.idle_minutes < 0:
        parser.error("--idle-minutes 不能小于 0")
    if args.port == 4319:
        parser.error("4319 已保留给旧服务")
    os.umask(0o077)

    if args.mode == "mcp":
        mcp_bridge_server(
            args.project,
            args.data_dir,
            port=args.port,
            autostart=not args.no_autostart,
        ).run(transport="stdio")
        return

    if args.mode == "serve":
        try:
            lock_fd = _acquire_serve_lock(args.data_dir)
        except HubError as exc:
            parser.error(f"{exc.code}: {exc}")
        sock: socket.socket | None = None
        try:
            try:
                sock = socket.create_server(("127.0.0.1", args.port))
            except OSError as exc:
                parser.error(f"PORT_IN_USE: 无法绑定 127.0.0.1:{args.port} ({exc})")
            with closing(Sessions(Paths(args.project, args.data_dir))) as store:
                events = EventBus()
                runner = Runner(events, idle_minutes=args.idle_minutes)
                service = Service(store, confirm, runner=runner, events=events)
                try:
                    asyncio.run(service.access.register(store.paths))
                except HubError as exc:
                    parser.error(f"{exc.code}: {exc}")

                import uvicorn

                app = http_app(service)

                class _HubServer(uvicorn.Server):
                    def handle_exit(self, sig: int, frame: object) -> None:
                        def _begin() -> None:
                            runner.begin_shutdown()
                            app.state.cancel_pending_probes()

                        try:
                            loop = asyncio.get_running_loop()
                        except RuntimeError:
                            _begin()
                        else:
                            loop.call_soon_threadsafe(_begin)
                        super().handle_exit(sig, frame)

                config = uvicorn.Config(
                    app,
                    log_level="warning",
                    timeout_graceful_shutdown=5,
                    access_log=False,
                )
                server = _HubServer(config)
                asyncio.run(server.serve(sockets=[sock]))
        finally:
            if sock is not None:
                with suppress(OSError):
                    sock.close()
            with suppress(OSError):
                os.close(lock_fd)
        return

    with closing(Sessions(Paths(args.project, args.data_dir))) as store:
        service = Service(store, confirm)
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


if __name__ == "__main__":
    main()
