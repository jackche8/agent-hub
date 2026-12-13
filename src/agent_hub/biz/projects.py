"""Console routing only. Every Service and every MCP process retains a single project."""

from pathlib import Path

from ..logic.common import HubError, Paths
from ..logic.projects import directory
from ..logic.sessions import Sessions
from .service import Service


class Projects:
    def __init__(self, start: Service):
        self.start = start.store.paths
        self.store = start.store
        self.access = start.access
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

    def resolve(self, key):
        key = key or self.start.key
        path = self.store.registered().get(key)
        if path is None or not path.is_dir() or path.resolve() != path:
            raise HubError("PROJECT_SCOPE", "找不到已添加的本机项目，请重新选择目录")
        if key not in self.services:
            self.services[key] = Service(
                Sessions(Paths(path, self.start.data)), self.access.confirm
            )
        return self.services[key]

    def close(self):
        for key, service in self.services.items():
            if key != self.start.key:
                service.store.close()
