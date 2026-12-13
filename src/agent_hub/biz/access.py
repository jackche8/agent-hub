"""One desktop approval boundary for local HTTP, MCP and project registration."""

from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext

from ..logic.common import HubError, Paths
from ..logic.preset_store import Store
from ..logic.tool_policy import Settings, widened


class Access:
    def __init__(
        self,
        store: Store,
        confirm,
        *,
        before_write: Callable[[], None] | None = None,
        track: Callable[[], AbstractContextManager[None]] | None = None,
    ):
        self.store = store
        self.confirm = confirm
        self._before_write = before_write or (lambda: None)
        self._track = track or nullcontext

    async def require(self, message):
        if len(message) > 3000:
            raise HubError("CONFIRM_LIMIT", "变更过多，无法完整展示，请分批提交")
        if await self.confirm(message) is not True:
            raise HubError("CONFIRM_CANCELLED", "用户取消桌面确认，已拒绝变更")

    async def register(self, paths: Paths):
        if self.store.registered().get(paths.key) == paths.project:
            return
        with self._track():
            await self.require(f"允许 Agent Hub 添加项目？\n{str(paths.project)!r}")
            self._before_write()
            if not paths.project.is_dir() or paths.project.resolve() != paths.project:
                raise HubError("PROJECT_PATH", "确认期间目录已改变，请重新选择")
            self.store.register(paths)

    async def configure(self, settings: Settings):
        with self._track():
            previous = self.store.settings()
            if changes := widened(previous, settings):
                await self.require("允许放宽所有项目的全局权限？\n" + "\n".join(changes))
            self._before_write()
            with self.store.write():
                if self.store.settings() != previous:
                    raise HubError("POLICY_CHANGED", "全局设置已改变，请刷新后重试")
                self.store.configure(settings)

    def preset_snapshot(self):
        active = {row["preset_id"]: row for row in self.store.presets()}
        return active, self.store.baselines()

    @staticmethod
    def preset_widening(rows, settings, previous):
        active, deleted = previous
        active_names = {(row["scope"], row["name"]): row for row in active.values()}

        def baselines_for(row):
            refs = []
            old = active.get(row["preset_id"])
            if old:
                refs.append(old)
            if not old or (old["scope"], old["name"]) != (row["scope"], row["name"]):
                if same := deleted.get((row["scope"], row["name"])):
                    refs.append(same)
                if row["scope"] != "global":
                    shared = active_names.get(("global", row["name"])) or deleted.get(
                        ("global", row["name"])
                    )
                    if shared:
                        refs.append(shared)
            return refs

        widened_rows = []
        for row in rows:
            added = []
            for base in baselines_for(row):
                for item in widened(settings, settings, base, row):
                    if item not in added:
                        added.append(item)
            if added:
                widened_rows.append((row, added))
        return widened_rows

    async def presets(self, apply, pid=None):
        """Preview the actual create/import/update (including role caps), never await under a DB lock."""
        snapshot = self.preset_snapshot
        with self._track():
            with self.store.write() as transaction:
                settings = self.store.settings()
                previous = snapshot()
                result = apply()
                rows = result["presets"] if "presets" in result else [result]
                changes = [
                    f"{row['scope']} {row['name']!r}: " + "；".join(added)
                    for row, added in self.preset_widening(rows, settings, previous)
                ]
                if not changes:
                    return result
                transaction.rollback()

            project = str(self.store.paths.project)
            await self.require(
                f"允许放宽预设权限？全局预设影响所有项目。\n项目：{project!r}\n"
                + "\n".join(changes)
            )
            self._before_write()
            with self.store.write():
                if self.store.settings() != settings or snapshot() != previous:
                    raise HubError("POLICY_CHANGED", "预设或全局设置已改变，请刷新后重试")
                return apply()
