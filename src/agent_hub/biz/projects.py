"""Console and internal multi-project routing sharing one Runner and EventBus."""

import asyncio
import logging
import sqlite3
from pathlib import Path

from ..logic.common import HubError, Paths
from ..logic.projects import directory
from ..logic.sessions import Sessions
from .runner import LOCK_RETRY_DELAYS, _is_lock_error
from .service import Service

logger = logging.getLogger(__name__)

LAZY_OPEN_BUSY_TIMEOUT_SEC = 0.005
STARTUP_RECOVER_BUSY_TIMEOUT_SEC = 0.015


class Projects:
    def __init__(self, start: Service):
        self.start = start.store.paths
        self.store = start.store
        self.access = start.access
        self.events = start.events
        self.runner = start.runner
        self.services = {self.start.key: start}

    async def add(self, raw):
        path = directory(raw)
        paths = Paths(path, self.start.data)
        await self.access.register(paths)
        return {"key": paths.key, "name": path.name or str(path)}

    def list(self):
        projects = []
        for key, path in self.store.registered().items():
            if path.is_dir() and path.resolve() == path:
                projects.append({"key": key, "name": path.name or str(path), "folder": str(path)})
        return {"projects": projects, "default": self.start.key}

    def candidates(self, name, size, modified):
        if (
            not isinstance(name, str)
            or not name
            or name in (".", "..")
            or Path(name).name != name
            or "\0" in name
        ):
            raise HubError("PROJECT_NAME", "请选择一个文件夹")
        # Chromium hides the absolute path but supplies native directory metadata.
        # Only consider siblings of known projects. Never scan the filesystem or
        # register a directory solely because its basename matches.
        candidates = {
            p.parent / name for p in self.store.registered().values() if (p.parent / name).is_dir()
        }
        match = None
        if len(candidates) == 1 and type(size) is int and type(modified) is int:
            candidate = next(iter(candidates))
            stat = candidate.stat()
            if (
                not candidate.is_symlink()
                and stat.st_size == size
                and stat.st_mtime_ns // 1_000_000 == modified
            ):
                match = str(candidate)
        return {"paths": sorted(map(str, candidates)), "match": match}

    async def _recover_with_retry(self, key: str, store: Sessions) -> None:
        last_exc: BaseException | None = None
        max_attempts = 1 + len(LOCK_RETRY_DELAYS)
        for attempt in range(max_attempts):
            if key in self.runner.recovered_projects:
                return
            try:
                with store.lock_timeout(int(LAZY_OPEN_BUSY_TIMEOUT_SEC * 1000)):
                    self.runner.recover_project(key, store)
                return
            except sqlite3.OperationalError as exc:
                last_exc = exc
                if _is_lock_error(exc) and attempt < len(LOCK_RETRY_DELAYS):
                    await asyncio.sleep(LOCK_RETRY_DELAYS[attempt])
                    continue
                raise HubError(
                    "STORAGE_UNAVAILABLE", f"项目数据库暂时被锁定，恢复未完成：{exc}"
                ) from exc
        raise HubError("STORAGE_UNAVAILABLE", f"项目数据库暂时被锁定，恢复未完成：{last_exc}")

    async def _get_or_open(self, key: str, path: Path) -> Service:
        if key not in self.services:
            last_exc: BaseException | None = None
            max_attempts = 1 + len(LOCK_RETRY_DELAYS)
            for attempt in range(max_attempts):
                if key in self.services:
                    break
                try:
                    store = Sessions(
                        Paths(path, self.start.data),
                        busy_timeout_sec=LAZY_OPEN_BUSY_TIMEOUT_SEC,
                    )
                    self.services[key] = Service(
                        store,
                        self.access.confirm,
                        runner=self.runner,
                        events=self.events,
                    )
                    break
                except sqlite3.OperationalError as exc:
                    last_exc = exc
                    if _is_lock_error(exc) and attempt < len(LOCK_RETRY_DELAYS):
                        await asyncio.sleep(LOCK_RETRY_DELAYS[attempt])
                        continue
                    raise HubError(
                        "STORAGE_UNAVAILABLE", f"项目数据库暂时被锁定，无法打开项目：{exc}"
                    ) from exc
            else:
                raise HubError(
                    "STORAGE_UNAVAILABLE", f"项目数据库暂时被锁定，无法打开项目：{last_exc}"
                )
        service = self.services[key]
        if key not in self.runner.recovered_projects:
            await self._recover_with_retry(key, service.store)
        return service

    async def resolve(self, key) -> Service:
        key = key or self.start.key
        path = self.store.registered().get(key)
        if path is None or not path.is_dir() or path.resolve() != path:
            raise HubError("PROJECT_SCOPE", "找不到已添加的本机项目，请重新选择目录")
        return await self._get_or_open(key, path)

    async def resolve_explicit(self, key: str | None) -> Service:
        """Resolve an explicit registered project key without falling back to the default project."""
        if not isinstance(key, str) or not key:
            raise HubError("PROJECT_NOT_REGISTERED", "缺少显式项目标识，请重新登记项目")
        path = self.store.registered().get(key)
        if path is None or not path.is_dir() or path.resolve() != path:
            raise HubError("PROJECT_NOT_REGISTERED", "项目未登记或目录不存在，请重新登记项目")
        return await self._get_or_open(key, path)

    def recover_all_on_startup(self) -> dict[str, int]:
        """Run single-project fault-tolerant startup recovery across all registered projects."""
        loaders = []
        for key, path in self.store.registered().items():

            def _load(k: str = key, p: Path = path) -> Sessions:
                if not p.is_dir() or p.resolve() != p:
                    raise FileNotFoundError(f"Project directory unavailable: {p}")
                if k not in self.services:
                    self.services[k] = Service(
                        Sessions(
                            Paths(p, self.start.data),
                            busy_timeout_sec=STARTUP_RECOVER_BUSY_TIMEOUT_SEC,
                        ),
                        self.access.confirm,
                        runner=self.runner,
                        events=self.events,
                    )
                return self.services[k].store

            loaders.append((key, _load))
        return self.runner.recover_on_startup(loaders)

    def broadcast_agent_summaries(self) -> int:
        """Broadcast fresh agent.updated summaries across all loaded projects after global config changes."""
        published = 0
        for key, service in list(self.services.items()):
            try:
                published += service.publish_project_summaries()
            except (HubError, sqlite3.Error, OSError) as exc:
                logger.warning("Failed to broadcast agent summaries for project %s: %s", key, exc)
        return published

    def close(self):
        for key, service in self.services.items():
            self.runner.clear_codex_skill_cache(key)
            if key != self.start.key:
                service.store.close()
